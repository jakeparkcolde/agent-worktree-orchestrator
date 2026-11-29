#!/usr/bin/env python3
"""Local-only unpushed commit monitor and pre-scan safety reporter; stdlib only."""
from __future__ import annotations

import datetime as dt
import importlib.util
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any


def _load_sibling(name: str):
    if __package__:
        mod = __import__(f'{__package__}.{name}', fromlist=[name])
        if name != 'keeper' or hasattr(mod, 'git'):
            return mod
    existing = sys.modules.get(name)
    if existing is not None and (name != 'keeper' or hasattr(existing, 'git')):
        return existing
    pkg_existing = sys.modules.get(f'keeper.{name}')
    if pkg_existing is not None and (name != 'keeper' or hasattr(pkg_existing, 'git')):
        return pkg_existing
    path = Path(__file__).resolve().parent / f'{name}.py'
    mod_name = f'keeper.{name}' if name in sys.modules else name
    spec = importlib.util.spec_from_file_location(mod_name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


k = _load_sibling('keeper')
roles = _load_sibling('roles')

KST = dt.timezone(dt.timedelta(hours=9))
ORIGIN_MAIN_REF = 'refs/remotes/origin/main'

DEFAULT_POLICY: dict[str, Any] = {
    'commit_threshold': 10,
    'core_commit_threshold': 5,
    'age_days': 3,
    'core_repos': ['agents', 'gitbap', 'naver-rank-tracker-handoff'],
    'repos': {},
}

VERDICT_LABELS: dict[str, str] = {
    'ready': '[푸시 가능]',
    'diverged': '[보류·기준선 정리 필요]',
    'blocked': '[비밀·용량 점검 필요]',
    'scan-unavailable': '[스캔 불가·비밀 점검 필요]',
    'freeze-expired': '[동결 만료·정책 확인 필요]',
}


def _normalize_today(today: dt.date | dt.datetime | str | None) -> dt.date:
    if today is None:
        return dt.datetime.now(KST).date()
    if isinstance(today, dt.datetime):
        return today.astimezone(KST).date() if today.tzinfo else today.date()
    if isinstance(today, dt.date):
        return today
    return dt.date.fromisoformat(str(today))


def load_policy(policy_path: Path | str | None) -> dict[str, Any]:
    """Load push-policy.json merged with sensible defaults."""
    policy = {
        'commit_threshold': DEFAULT_POLICY['commit_threshold'],
        'core_commit_threshold': DEFAULT_POLICY['core_commit_threshold'],
        'age_days': DEFAULT_POLICY['age_days'],
        'core_repos': list(DEFAULT_POLICY['core_repos']),
        'repos': {},
    }
    if policy_path is None:
        return policy
    path = Path(policy_path)
    if not path.is_file():
        return policy
    try:
        raw = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return policy
    if not isinstance(raw, dict):
        return policy

    for key in ('commit_threshold', 'core_commit_threshold', 'age_days'):
        val = raw.get(key)
        if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
            policy[key] = val
    if isinstance(raw.get('core_repos'), list):
        policy['core_repos'] = [str(x) for x in raw['core_repos'] if isinstance(x, str)]
    if isinstance(raw.get('repos'), dict):
        policy['repos'] = {
            str(rk): rv
            for rk, rv in raw['repos'].items()
            if isinstance(rv, dict)
        }
    return policy


def _repo_policy_override(repo_path: Path, policy: dict[str, Any]) -> dict[str, Any] | None:
    repos = policy.get('repos', {})
    for candidate in (str(repo_path), str(repo_path.resolve()), repo_path.name):
        if candidate in repos and isinstance(repos[candidate], dict):
            return repos[candidate]
    return None


def is_forbidden_env(path_str: str) -> bool:
    """Return True for .env* files except .env.example / .env.sample / .env.template."""
    name = Path(path_str).name.lower()
    if not name.startswith('.env'):
        return False
    return not re.search(r'(?:^|[._-])(example|sample|template)(?:$|[._-])', name)


def _has_origin_main(repo: Path) -> bool:
    code, _, _ = k.git(repo, 'remote', 'get-url', 'origin')
    if code != 0:
        return False
    code, _, _ = k.git(repo, 'show-ref', '--verify', '--quiet', ORIGIN_MAIN_REF)
    return code == 0


def _valid_nonneg_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool) and val >= 0


def _classify_repo(
    repo: Path,
    policy: dict[str, Any],
    today: dt.date,
) -> dict[str, Any]:
    override = _repo_policy_override(repo, policy)
    has_origin_main = _has_origin_main(repo)

    if override and override.get('policy') in ('push-alert', 'frozen', 'local-only'):
        mode = override['policy']
        reason = str(override.get('reason') or '')
        until_raw = override.get('until')
    else:
        reason = ''
        until_raw = None
        if repo.name == 'Studio_base' or not has_origin_main:
            mode = 'local-only'
        else:
            mode = 'push-alert'

    freeze_expired = False
    until_str: str | None = None
    if mode == 'frozen' and isinstance(until_raw, str) and until_raw.strip():
        until_str = until_raw.strip()
        try:
            until_date = dt.date.fromisoformat(until_str)
            if today > until_date:
                freeze_expired = True
        except ValueError:
            pass

    core_repos = set(policy.get('core_repos', []))
    is_core = repo.name in core_repos or str(repo) in core_repos or str(repo.resolve()) in core_repos

    commit_threshold = (
        override['commit_threshold']
        if override and _valid_nonneg_int(override.get('commit_threshold'))
        else (policy['core_commit_threshold'] if is_core else policy['commit_threshold'])
    )
    age_days = (
        override['age_days']
        if override and _valid_nonneg_int(override.get('age_days'))
        else policy['age_days']
    )

    return {
        'policy': mode,
        'reason': reason,
        'until': until_str,
        'freeze_expired': freeze_expired,
        'has_origin_main': has_origin_main,
        'is_core': is_core,
        'commit_threshold': commit_threshold,
        'age_days': age_days,
    }


def _resolve_git_dir(repo: Path) -> tuple[str | None, str | None]:
    """Resolve absolute git dir for a repo or linked worktree without relying on worktree root."""
    code, gd_out, gd_err = k.git(repo, 'rev-parse', '--path-format=absolute', '--git-dir')
    if code == 0 and gd_out.strip():
        return os.fsdecode(gd_out.strip()), None
    code, gd_out, gd_err = k.git(repo, 'rev-parse', '--git-dir')
    if code != 0 or not gd_out.strip():
        return None, f'git rev-parse --git-dir failed: {gd_err or code}'
    raw = os.fsdecode(gd_out.strip())
    p = Path(raw)
    if not p.is_absolute():
        p = repo / p
    return os.path.abspath(str(p)), None


def _scan_unpushed_commits(repo: Path) -> dict[str, Any]:
    """Run local-only diff/blob/env/gitleaks pre-scan on origin/main..HEAD."""
    rev_range = f'{ORIGIN_MAIN_REF}..HEAD'
    diff_range = f'{ORIGIN_MAIN_REF}...HEAD'
    touched_paths: set[str] = set()
    oversized: list[dict[str, Any]] = []
    forbidden_env: list[str] = []
    gitleaks_findings: list[dict[str, str]] = []
    scan_error: str | None = None
    scanner_missing = False

    # 1. Diff file names introduced on HEAD since merge-base with origin/main (three-dot)
    code, diff_out, diff_err = k.git(repo, 'diff', '--name-only', '-z', diff_range, timeout=120)
    if code != 0:
        return {
            'oversized': [],
            'forbidden_env': [],
            'gitleaks_findings': [],
            'scan_error': f'git diff failed: {diff_err or code}',
            'scanner_missing': False,
        }
    for entry in diff_out.split(b'\0'):
        if entry:
            touched_paths.add(os.fsdecode(entry))

    # 2. All objects introduced in origin/main..HEAD (catches oversized blobs & intermediate files)
    code, obj_out, obj_err = k.git(repo, 'rev-list', '--objects', rev_range, timeout=120)
    if code != 0:
        return {
            'oversized': [],
            'forbidden_env': [],
            'gitleaks_findings': [],
            'scan_error': f'git rev-list --objects failed: {obj_err or code}',
            'scanner_missing': False,
        }
    oid_to_path: dict[str, str] = {}
    for raw_line in obj_out.splitlines():
        if not raw_line:
            continue
        parts = raw_line.split(b' ', 1)
        oid = parts[0].decode('ascii', 'replace')
        if len(parts) == 2 and parts[1]:
            rel = os.fsdecode(parts[1])
            touched_paths.add(rel)
            oid_to_path.setdefault(oid, rel)

    if oid_to_path:
        batch_in = ('\n'.join(oid_to_path.keys()) + '\n').encode('ascii')
        code, sz_out, sz_err = k.git(
            repo,
            'cat-file',
            '--batch-check=%(objectname) %(objecttype) %(objectsize)',
            data=batch_in,
            timeout=120,
        )
        if code != 0:
            return {
                'oversized': [],
                'forbidden_env': [],
                'gitleaks_findings': [],
                'scan_error': f'git cat-file size check failed: {sz_err or code}',
                'scanner_missing': False,
            }
        for line in sz_out.splitlines():
            bits = line.split()
            if len(bits) >= 2 and bits[1] == b'missing':
                missing_oid = bits[0].decode('ascii', 'replace')
                return {
                    'oversized': [],
                    'forbidden_env': [],
                    'gitleaks_findings': [],
                    'scan_error': f'git cat-file object missing: {missing_oid}',
                    'scanner_missing': False,
                }
            if len(bits) != 3 or not bits[2].isdigit():
                return {
                    'oversized': [],
                    'forbidden_env': [],
                    'gitleaks_findings': [],
                    'scan_error': f'git cat-file unexpected output: {line.decode("ascii", "replace")}',
                    'scanner_missing': False,
                }
            if bits[1] == b'blob':
                oid = bits[0].decode('ascii', 'replace')
                size = int(bits[2])
                if size > k.MAX_FILE:
                    oversized.append({'path': k.nfc(oid_to_path.get(oid, oid)), 'bytes': size})

    for rel in sorted(touched_paths):
        if is_forbidden_env(rel):
            forbidden_env.append(k.nfc(rel))

    # 3. Run gitleaks fail-closed on origin/main..HEAD via isolated empty target dir + GIT_DIR
    #    so a target repo's .gitleaks.toml can NEVER override gitleaks default rules.
    try:
        executable = k.gitleaks_executable()
    except RuntimeError as e:
        scanner_missing = True
        scan_error = str(e)
        return {
            'oversized': oversized,
            'forbidden_env': forbidden_env,
            'gitleaks_findings': [],
            'scan_error': scan_error,
            'scanner_missing': scanner_missing,
        }

    git_dir, gd_err = _resolve_git_dir(repo)
    if not git_dir:
        return {
            'oversized': oversized,
            'forbidden_env': forbidden_env,
            'gitleaks_findings': [],
            'scan_error': gd_err or 'git dir unavailable',
            'scanner_missing': False,
        }

    with tempfile.TemporaryDirectory(prefix='keeper-push-scan-') as empty_dir, \
            tempfile.TemporaryDirectory(prefix='keeper-push-ign-') as ign:
        scan_env = os.environ.copy()
        for key in ('GITLEAKS_CONFIG', 'GITLEAKS_CONFIG_TOML', 'GIT_WORK_TREE', 'GIT_COMMON_DIR'):
            scan_env.pop(key, None)
        scan_env['GIT_DIR'] = git_dir
        scan_env['GIT_OPTIONAL_LOCKS'] = '0'
        scan_env['GOMAXPROCS'] = '4'
        code, out, err = k.run(
            [
                executable,
                'git',
                '--log-opts',
                rev_range,
                '--redact=100',
                '--no-banner',
                '--log-level=error',
                '--report-format=json',
                '--report-path=-',
                '--gitleaks-ignore-path',
                ign,
                '--ignore-gitleaks-allow',
                '--',
                empty_dir,
            ],
            cwd=empty_dir,
            env=scan_env,
            timeout=600,
        )
        if code not in (0, 1):
            scan_error = f'gitleaks exited {code}: {err or "scan error"}'
        else:
            try:
                raw_findings = json.loads(out.decode('utf-8', 'replace')) if out.strip() else []
            except (ValueError, TypeError):
                raw_findings = None
                scan_error = 'invalid gitleaks json report'
            if scan_error is None:
                if raw_findings is None:
                    raw_findings = []
                if not isinstance(raw_findings, list) or (code == 1 and not raw_findings) or (code == 0 and raw_findings):
                    scan_error = 'inconsistent gitleaks report'
                else:
                    # Retain only file path and rule ID; never retain secret values.
                    seen: set[tuple[str, str]] = set()
                    for item in raw_findings:
                        if not isinstance(item, dict):
                            scan_error = 'malformed gitleaks finding'
                            break
                        file_name = str(item.get('File') or '')
                        rule_id = str(item.get('RuleID') or '')
                        key = (k.nfc(file_name), rule_id)
                        if key not in seen:
                            seen.add(key)
                            gitleaks_findings.append({'file': key[0], 'rule': key[1]})

    return {
        'oversized': oversized,
        'forbidden_env': forbidden_env,
        'gitleaks_findings': gitleaks_findings,
        'scan_error': scan_error,
        'scanner_missing': scanner_missing,
    }


def inspect_repo(
    repo_path: Path | str,
    policy: dict[str, Any],
    today: dt.date,
) -> dict[str, Any]:
    """Inspect a single repository locally without git fetch or git push."""
    repo = Path(repo_path)
    meta = _classify_repo(repo, policy, today)
    result: dict[str, Any] = {
        'path': str(repo),
        'name': repo.name,
        'policy': meta['policy'],
        'reason': meta['reason'],
        'until': meta['until'],
        'freeze_expired': meta['freeze_expired'],
        'commit_threshold': meta['commit_threshold'],
        'age_days_threshold': meta['age_days'],
        'head': None,
        'ahead': 0,
        'behind': 0,
        'oldest_unpushed_date': None,
        'latest_unpushed_date': None,
        'oldest_unpushed_age_days': 0,
        'alert': False,
        'verdict': None,
        'verdict_label': None,
        'scan': None,
    }

    if meta['policy'] == 'local-only':
        return result

    if not meta['has_origin_main']:
        # Configured explicitly as frozen/push-alert without origin/main
        if meta['freeze_expired']:
            result['alert'] = True
            result['verdict'] = 'freeze-expired'
            result['verdict_label'] = VERDICT_LABELS['freeze-expired']
        return result

    code, head_raw, err = k.git(repo, 'rev-parse', 'HEAD')
    if code != 0:
        result['error'] = f'HEAD unavailable: {err or code}'
        return result
    result['head'] = head_raw.decode('ascii', 'replace').strip()

    code, ahead_raw, err = k.git(repo, 'rev-list', '--count', f'{ORIGIN_MAIN_REF}..HEAD')
    if code != 0:
        result['error'] = f'ahead count failed: {err or code}'
        return result
    ahead = int(ahead_raw.decode('ascii').strip() or '0')

    code, behind_raw, err = k.git(repo, 'rev-list', '--count', f'HEAD..{ORIGIN_MAIN_REF}')
    if code != 0:
        result['error'] = f'behind count failed: {err or code}'
        return result
    behind = int(behind_raw.decode('ascii').strip() or '0')

    result['ahead'] = ahead
    result['behind'] = behind

    if ahead > 0:
        code, ts_raw, _ = k.git(repo, 'log', '--format=%ct', f'{ORIGIN_MAIN_REF}..HEAD')
        if code == 0:
            stamps = [int(x) for x in ts_raw.decode('ascii', 'replace').split() if x.isdigit()]
            if stamps:
                oldest_dt = dt.datetime.fromtimestamp(min(stamps), tz=KST).date()
                latest_dt = dt.datetime.fromtimestamp(max(stamps), tz=KST).date()
                result['oldest_unpushed_date'] = oldest_dt.isoformat()
                result['latest_unpushed_date'] = latest_dt.isoformat()
                result['oldest_unpushed_age_days'] = max(0, (today - oldest_dt).days)

    if meta['policy'] == 'frozen':
        if not meta['freeze_expired']:
            return result
        result['alert'] = True
        if ahead == 0:
            result['verdict'] = 'diverged' if behind > 0 else 'freeze-expired'
            result['verdict_label'] = VERDICT_LABELS[result['verdict']]
            return result
    else:
        exceeds = (
            ahead >= meta['commit_threshold']
            or (ahead > 0 and result['oldest_unpushed_age_days'] >= meta['age_days'])
        )
        if not exceeds:
            return result
        result['alert'] = True

    scan = _scan_unpushed_commits(repo)
    result['scan'] = scan

    if scan['scanner_missing']:
        verdict = 'scan-unavailable'
    elif scan['scan_error'] or scan['gitleaks_findings'] or scan['oversized'] or scan['forbidden_env']:
        verdict = 'blocked'
    elif behind > 0:
        verdict = 'diverged'
    else:
        verdict = 'ready'

    result['verdict'] = verdict
    result['verdict_label'] = VERDICT_LABELS[verdict]
    return result


def format_push_alert(report: dict[str, Any] | list[dict[str, Any]], today: dt.date | str | None = None) -> str:
    """Format batched Korean alert message for unpushed repositories."""
    items = report.get('alerts', []) if isinstance(report, dict) else list(report)
    if not items:
        return ''
    today_str = _normalize_today(today).isoformat()
    lines = [f'[미푸시 저장소 점검 · {today_str}]']
    for idx, item in enumerate(items, start=1):
        name = item.get('name') or Path(item.get('path', '')).name
        ahead = item.get('ahead', 0)
        behind = item.get('behind', 0)
        oldest = item.get('oldest_unpushed_date')
        latest = item.get('latest_unpushed_date')
        verdict_label = item.get('verdict_label') or VERDICT_LABELS.get(item.get('verdict') or '', '[점검 필요]')

        date_part = ''
        if oldest and latest:
            date_part = f' ({oldest})' if oldest == latest else f' ({oldest} ~ {latest})'

        extras: list[str] = []
        if item.get('freeze_expired'):
            until = item.get('until')
            extras.append(f'동결 만료({until})' if until else '동결 만료')
        if behind > 0:
            extras.append(f'behind {behind}')
        scan = item.get('scan') or {}
        if scan.get('gitleaks_findings'):
            extras.append(f"비밀 감지 {len(scan['gitleaks_findings'])}건")
        if scan.get('oversized'):
            extras.append(f"50MB 초과 {len(scan['oversized'])}건")
        if scan.get('forbidden_env'):
            extras.append(f".env 포함 {len(scan['forbidden_env'])}건")

        suffix = f" ({', '.join(extras)})" if extras else ''
        lines.append(f'{idx}. {name} — 미푸시 {ahead}건{date_part} {verdict_label}{suffix}')

    lines.append('→ "1, 2번 푸시해줘"로 승인해 주시면 사전 재확인 후 실행합니다.')
    return '\n'.join(lines)


def _load_alert_state(state_file: Path) -> dict[str, dict[str, str]]:
    try:
        raw = json.loads(state_file.read_text(encoding='utf-8'))
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def _default_roots(state_dir: Path) -> list[Path]:
    candidates = k.moved_roots() + k.primary_roots(state_dir / 'config.json')
    return list(dict.fromkeys(candidates))


def run_push_check(
    roots: list[Path | str] | None = None,
    state_dir: Path | str = k.STATE,
    policy_path: Path | str | None = None,
    active_path: Path | str = roles.DEFAULT_ACTIVE_JSON,
    dry_run: bool = True,
    notify: bool = False,
    today: dt.date | dt.datetime | str | None = None,
    hc_bin: Any = 'hc',
) -> dict[str, Any]:
    """Check repositories for unpushed commits and optionally send 1 batched alert."""
    state_root = Path(state_dir)
    today_date = _normalize_today(today)
    today_str = today_date.isoformat()
    effective_policy_path = Path(policy_path) if policy_path is not None else (state_root / 'push-policy.json')
    policy = load_policy(effective_policy_path)

    repo_list = [Path(r) for r in roots] if roots is not None else _default_roots(state_root)
    repos_report = [inspect_repo(r, policy, today_date) for r in repo_list]
    alertable = [r for r in repos_report if r.get('alert')]

    alert_state_file = state_root / 'push-alert-state.json'
    alert_state = _load_alert_state(alert_state_file)

    new_alerts: list[dict[str, Any]] = []
    deduped: list[str] = []
    for item in alertable:
        key = k.nfc(item['path'])
        prev = alert_state.get(key)
        head_sig = item.get('head') or ('freeze-expired:' + str(item.get('until') or ''))
        if isinstance(prev, dict) and prev.get('date') == today_str and prev.get('head') == head_sig:
            deduped.append(item['path'])
        else:
            new_alerts.append(item)

    message = format_push_alert({'alerts': new_alerts}, today_date) if new_alerts else ''

    notify_status = 'none'
    notify_reason = ''
    notify_target: str | None = None

    if notify:
        if not new_alerts:
            notify_status = 'no-alerts'
        elif dry_run:
            notify_status = 'dry-run'
        else:
            target = roles.resolve_overall_lead(active_path=active_path, hc_bin=hc_bin)
            notify_target = target
            if not target:
                notify_status = 'deferred'
                notify_reason = 'overall-lead unresolved'
            else:
                safe, reason = roles.is_pane_safe_to_send(target, hc_bin=hc_bin)
                if not safe:
                    notify_status = 'deferred'
                    notify_reason = reason
                else:
                    prefix = roles._cmd_prefix(hc_bin)
                    code, _, err = roles._run_cmd([*prefix, 'send', target, message], timeout=15)
                    if code == 0:
                        notify_status = 'sent'
                        for item in new_alerts:
                            key = k.nfc(item['path'])
                            head_sig = item.get('head') or ('freeze-expired:' + str(item.get('until') or ''))
                            alert_state[key] = {'date': today_str, 'head': head_sig}
                        k.atomic_json(alert_state_file, alert_state)
                    else:
                        notify_status = 'error'
                        notify_reason = err or f'hc send exited {code}'

    report = {
        'timestamp': k.iso(),
        'today': today_str,
        'dry_run': dry_run,
        'notify': notify,
        'notify_status': notify_status,
        'notify_reason': notify_reason,
        'notify_target': notify_target,
        'repos': repos_report,
        'alerts': new_alerts,
        'all_alertable_count': len(alertable),
        'deduped': deduped,
        'message': message,
    }
    if not dry_run:
        k.atomic_json(state_root / 'push-check-latest.json', report)
    return report
