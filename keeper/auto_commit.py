#!/usr/bin/env python3
"""3-tier autonomous idle-commit safety engine (Option 3-B); stdlib only."""
from __future__ import annotations

import collections
import datetime as dt
import hashlib
import importlib.util
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import time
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
AUTOSAVE_REF_PREFIX = 'refs/heads/wip/auto-save/'
MAX_AUTOSAVE_REFS = 7
MAX_MTIME_FILES = 5000
SKIP_MTIME_PARTS = {'.git', 'node_modules'}


def _now_ts(now: float | int | dt.datetime | None) -> float:
    if now is None:
        return time.time()
    if isinstance(now, dt.datetime):
        if now.tzinfo is None:
            return now.replace(tzinfo=KST).timestamp()
        return now.timestamp()
    return float(now)


def _kst_date_from_ts(ts: float) -> dt.date:
    return dt.datetime.fromtimestamp(ts, tz=KST).date()


def sanitize_slug(repo_name: str, worktree_name: str) -> str:
    """Build a git-ref-safe slug `<repo>__<worktree>` without non-ASCII collisions."""
    raw = f'{repo_name}__{worktree_name}'
    has_non_ascii = any(ord(ch) > 127 for ch in raw)
    cleaned = re.sub(r'[^A-Za-z0-9._-]+', '-', raw)
    cleaned = re.sub(r'-{2,}', '-', cleaned)
    cleaned = re.sub(r'\.{2,}', '.', cleaned)
    cleaned = cleaned.strip('.-')
    if cleaned.endswith('.lock'):
        cleaned = cleaned[:-5].rstrip('.-')
    if has_non_ascii or not cleaned:
        short_hash = hashlib.sha256(raw.encode('utf-8')).hexdigest()[:6]
        base = cleaned or 'worktree'
        return f'{base}-{short_hash}'
    return cleaned


def _parse_porcelain_z(raw: bytes) -> list[tuple[str, str]]:
    """Parse `git status --porcelain=v1 -z` into list of (xy_status, path)."""
    tokens = raw.split(b'\0')
    entries: list[tuple[str, str]] = []
    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        i += 1
        if not tok or len(tok) < 4:
            continue
        xy = tok[:2].decode('ascii', 'replace')
        path = os.fsdecode(tok[3:])
        entries.append((xy, path))
        # Rename/copy entries are followed by a second NUL-delimited source path
        if 'R' in xy or 'C' in xy:
            if i < n:
                i += 1
    return entries


def _compute_change_signature(wt: Path, status_raw: bytes, entries: list[tuple[str, str]]) -> str:
    sig = hashlib.sha256(status_raw)
    for _, rel in entries[:MAX_MTIME_FILES]:
        f = wt / rel
        try:
            st = f.lstat()
            sig.update(os.fsencode(rel))
            sig.update(f'{st.st_size}:{st.st_mtime_ns}'.encode('ascii'))
        except OSError:
            pass
    return sig.hexdigest()


def _load_json_dict(path: Path) -> dict[str, Any]:
    try:
        raw = json.loads(path.read_text(encoding='utf-8'))
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def _measure_idle_hours(
    wt: Path,
    entries: list[tuple[str, str]],
    keeper_state: dict[str, Any],
    now_ts: float,
) -> float:
    """Measure newest mtime across changed/untracked files without traversing huge trees."""
    newest_mtime: float | None = None
    inspected = 0
    for _, rel in entries:
        if inspected >= MAX_MTIME_FILES:
            break
        parts = Path(rel).parts
        if any(part in SKIP_MTIME_PARTS for part in parts):
            continue
        f = wt / rel
        inspected += 1
        try:
            st = f.lstat()
            if newest_mtime is None or st.st_mtime > newest_mtime:
                newest_mtime = st.st_mtime
        except OSError:
            continue

    if newest_mtime is None:
        # Fallback to keeper state.json first_seen if e.g. only deletions exist
        key = k.nfc(str(wt))
        entry = keeper_state.get(key) or keeper_state.get(k.nfc(str(wt.resolve())))
        if isinstance(entry, dict) and isinstance(entry.get('first_seen'), str):
            try:
                newest_mtime = dt.datetime.fromisoformat(entry['first_seen']).timestamp()
            except ValueError:
                newest_mtime = None

    if newest_mtime is None:
        # Fallback to worktree git index mtime
        m = k.metadata(wt)
        if m is not None:
            try:
                newest_mtime = (m / 'index').stat().st_mtime
            except OSError:
                newest_mtime = None

    if newest_mtime is None:
        return 0.0
    return round(max(0.0, (now_ts - newest_mtime) / 3600.0), 3)


def _check_lsof_empty(wt: Path, lsof_bin: Any = 'lsof') -> tuple[bool, str]:
    """Return (True, 'ok') only when lsof +D confirms zero open files."""
    prefix = roles._cmd_prefix(lsof_bin)
    code, out, err = k.run([*prefix, '+D', str(wt)], timeout=90)
    if code == 0 or out:
        return False, 'open files found (lsof)'
    if code != 1 or err:
        return False, f'lsof failed: {err or f"exit {code}"}'
    return True, 'ok'


def _load_live_herdr_cwds(hc_bin: Any = 'hc') -> tuple[bool, list[str], str]:
    """Query `hc ls --json` for live local terminal cwds."""
    prefix = roles._cmd_prefix(hc_bin)
    code, out, err = roles._run_cmd([*prefix, 'ls', '--json'], timeout=30)
    if code != 0:
        return False, [], f'hc ls failed (exit {code}): {err or "unavailable"}'
    try:
        data = json.loads(out.decode('utf-8', 'replace'))
    except (ValueError, TypeError):
        return False, [], 'hc ls returned invalid json'
    if not isinstance(data, dict) or not isinstance(data.get('terminals'), list):
        return False, [], 'hc ls returned malformed payload'

    cwds: list[str] = []
    for term in data['terminals']:
        if not isinstance(term, dict):
            continue
        addr = str(term.get('address') or '')
        if '/' in addr:
            continue
        if term.get('state') == 'live' and isinstance(term.get('cwd'), str) and term['cwd']:
            try:
                cwds.append(k.nfc(str(Path(term['cwd']).resolve())))
            except OSError:
                cwds.append(k.nfc(term['cwd']))
    return True, cwds, 'ok'


def _cwd_inside_worktree(wt: Path, live_cwds: list[str]) -> bool:
    wt_norm = k.nfc(str(wt.resolve()))
    prefix = wt_norm.rstrip('/') + '/'
    return any(cwd == wt_norm or cwd.startswith(prefix) for cwd in live_cwds)


def _is_terminal_dead(address: str, hc_bin: Any = 'hc') -> bool:
    """Return True ONLY when `hc get <addr> --json` confirms not_found or state != 'live'."""
    prefix = roles._cmd_prefix(hc_bin)
    code, out, _ = roles._run_cmd([*prefix, 'get', address, '--json'], timeout=15)
    if code == 125:
        # Command execution/timeout failure; fail safe (do not assume dead)
        return False
    if code != 0:
        try:
            err_obj = json.loads(out.decode('utf-8', 'replace'))
            if isinstance(err_obj, dict) and isinstance(err_obj.get('error'), dict):
                if err_obj['error'].get('kind') == 'not_found':
                    return True
        except (ValueError, TypeError):
            pass
        # Arbitrary non-zero exit without explicit not_found: fail safe (NOT dead)
        return False
    try:
        info = json.loads(out.decode('utf-8', 'replace'))
    except (ValueError, TypeError):
        return False
    if not isinstance(info, dict):
        return False
    state = info.get('state')
    if not isinstance(state, str):
        return False
    return state != 'live'


def _validate_worktree_metadata(wt: Path, shared_meta: set[str]) -> tuple[bool, str]:
    if wt.is_symlink():
        return False, 'symlink'
    if not wt.is_dir():
        return False, 'missing-dir'
    m = k.metadata(wt)
    if m is None or not m.is_dir():
        return False, 'broken-git'
    if str(m) in shared_meta:
        return False, 'shared-metadata'
    try:
        reverse = (m / 'gitdir').read_text(encoding='utf-8').strip()
        if Path(reverse).resolve() != (wt / '.git').resolve():
            return False, 'broken-git'
        top = Path(k.gout(wt, 'rev-parse', '--show-toplevel')).resolve()
        if top != wt.resolve():
            return False, 'broken-git'
    except (OSError, ValueError, RuntimeError):
        return False, 'broken-git'
    return True, 'ok'


def _resolve_repo_name(wt: Path) -> str:
    code, listing, _ = k.git(wt, 'worktree', 'list', '--porcelain', '-z')
    if code == 0 and listing.startswith(b'worktree '):
        primary = Path(os.fsdecode(listing.split(b'\0', 1)[0][9:]))
        if primary.name:
            return primary.name
    return wt.parent.name or 'repo'


def _checked_out_branch_refs(wt: Path) -> set[str]:
    """Return all checked-out branch refs (`refs/heads/...`) across all worktrees of the repo."""
    code, listing, err = k.git(wt, 'worktree', 'list', '--porcelain', '-z')
    if code != 0:
        raise RuntimeError(f'git worktree list failed: {err or code}')
    checked_out: set[str] = set()
    for token in listing.split(b'\0'):
        if token.startswith(b'branch '):
            ref_name = os.fsdecode(token[7:]).strip()
            if ref_name:
                checked_out.add(ref_name)
    return checked_out


def _latest_autosave_ref(wt: Path, slug: str) -> tuple[str, str, str] | None:
    """Return (refname, commit_oid, tree_oid) of latest wip/auto-save/<slug>-YYYYMMDD ref."""
    prefix = f'{AUTOSAVE_REF_PREFIX}{slug}-'
    code, out, err = k.git(
        wt,
        'for-each-ref',
        '--format=%(refname) %(objectname) %(tree) %(symref)',
        AUTOSAVE_REF_PREFIX,
    )
    if code != 0:
        raise RuntimeError('cannot inspect previous auto-save refs: ' + err)
    pattern = re.compile(re.escape(prefix) + r'\d{8}$')
    candidates: list[tuple[str, str, str]] = []
    for line in out.decode('ascii', 'replace').splitlines():
        fields = line.split()
        if len(fields) == 3 and pattern.fullmatch(fields[0]):
            candidates.append((fields[0], fields[1], fields[2]))
    if not candidates:
        return None
    return max(candidates, key=lambda item: item[0])


def create_isolated_autosave_commit(
    wt: Path,
    now_ts: float,
    exclude: list[str] | None = None,
) -> dict[str, Any]:
    """Create a non-destructive commit on refs/heads/wip/auto-save/<slug>-<YYYYMMDD>.

    Never modifies the working tree, real .git/index, checked-out HEAD, or main,
    and never executes git push.
    """
    wt = Path(wt)
    if wt.is_symlink() or Path(k.gout(wt, 'rev-parse', '--show-toplevel')).resolve() != wt.resolve():
        return {'status': 'error', 'error': 'invalid worktree root'}

    # Resolve HEAD or valid unborn HEAD
    code, head_raw, head_err = k.git(wt, 'rev-parse', '--verify', 'HEAD^{commit}')
    if code == 0:
        head: str | None = head_raw.decode('ascii').strip()
        code_t, head_tree_raw, _ = k.git(wt, 'rev-parse', 'HEAD^{tree}')
        head_tree: str | None = head_tree_raw.decode('ascii').strip() if code_t == 0 else None
    else:
        symcode, symraw, _ = k.git(wt, 'symbolic-ref', '--quiet', 'HEAD')
        symbolic = symraw.decode('utf-8', 'replace').strip()
        if (
            symcode
            or not symbolic.startswith('refs/heads/')
            or k.git(wt, 'check-ref-format', symbolic)[0] != 0
            or not k.absent_loose_branch(wt, symbolic)
            or k.git(wt, 'show-ref', '--verify', '--quiet', symbolic)[0] != 1
        ):
            return {'status': 'error', 'error': 'cannot establish HEAD: ' + head_err}
        head = None
        head_tree = None

    # Fail closed immediately if gitleaks is unavailable
    try:
        k.gitleaks_executable()
    except RuntimeError as e:
        return {'status': 'scan-unavailable', 'error': str(e)}

    # Collect working/tracked/untracked files using the exact same filters as keeper.py
    code, out, err = k.git(wt, 'ls-files', '-z', '--cached', '--others', '--exclude-standard', timeout=120)
    if code != 0:
        return {'status': 'error', 'error': err or 'ls-files failed'}
    names = list(dict.fromkeys(os.fsdecode(x) for x in out.split(b'\0') if x))

    code, tracked_raw, err = k.git(wt, 'ls-files', '-z', '--cached', timeout=120)
    if code != 0:
        return {'status': 'error', 'error': err or 'ls-files cached failed'}
    tracked = {os.fsdecode(x) for x in tracked_raw.split(b'\0') if x}

    norm: dict[str, list[str]] = collections.defaultdict(list)
    for name in names:
        norm[k.nfc(name)].append(name)
    collisions = {name for variants in norm.values() if len(set(variants)) > 1 for name in variants}

    skipped: list[dict[str, Any]] = []
    eligible: list[str] = []
    deleted_working: set[str] = set()
    for name in names:
        f = wt / name
        if name in collisions:
            skipped.append({'path': k.nfc(name), 'reason': 'unicode collision'})
            continue
        if k.is_secret(name):
            skipped.append({'path': k.nfc(name), 'reason': 'secret name'})
            continue
        if not f.exists() and not f.is_symlink():
            deleted_working.add(name)
            continue
        try:
            st = f.lstat()
        except OSError:
            skipped.append({'path': k.nfc(name), 'reason': 'unreadable'})
            continue
        if not stat.S_ISREG(st.st_mode):
            skipped.append({'path': k.nfc(name), 'reason': 'non-regular working file'})
            continue
        if st.st_size > k.MAX_FILE:
            skipped.append({'path': k.nfc(name), 'reason': 'over 50 MB', 'bytes': st.st_size, 'count': 1})
            continue
        if name == '.gitleaks.toml':
            skipped.append({'path': name, 'reason': 'scanner configuration'})
            continue
        eligible.append(name)

    # Exclude files with git clean filters (never invoke arbitrary filters)
    if eligible:
        raw_names = b'\0'.join(os.fsencode(x) for x in eligible) + b'\0'
        code, attrs, err = k.git(wt, 'check-attr', '-z', '--stdin', 'filter', data=raw_names, timeout=120)
        if code != 0:
            return {'status': 'error', 'error': 'filter check failed: ' + err}
        fields = attrs.split(b'\0')
        filtered: set[str] = set()
        for pos in range(0, len(fields) - 2, 3):
            if fields[pos + 2] not in (b'unspecified', b'unset'):
                fname = os.fsdecode(fields[pos])
                filtered.add(fname)
                skipped.append({'path': k.nfc(fname), 'reason': 'git clean filter'})
        eligible = [n for n in eligible if n not in filtered]

    eligible, work_sizes = k.plan_bulk(wt, eligible, tracked, exclude or [], skipped)

    try:
        baseline = k.head_entries(wt, head)
        algorithm = k.gout(wt, 'rev-parse', '--show-object-format')
        if algorithm not in ('sha1', 'sha256'):
            return {'status': 'error', 'error': 'unsupported object format'}
    except RuntimeError as e:
        return {'status': 'error', 'error': str(e)}

    with tempfile.TemporaryDirectory(prefix='keeper-autosave-') as tmp:
        tmp_path = Path(tmp)
        idx = str(tmp_path / 'index')
        idx_env = {
            'GIT_INDEX_FILE': idx,
            'GIT_LITERAL_PATHSPECS': '1',
            'GIT_AUTHOR_NAME': 'worktree-keeper',
            'GIT_AUTHOR_EMAIL': 'worktree-keeper@local',
            'GIT_COMMITTER_NAME': 'worktree-keeper',
            'GIT_COMMITTER_EMAIL': 'worktree-keeper@local',
        }

        # 1. Read current HEAD tree into temp index (never touching live .git/index)
        code, _, err = k.git(wt, 'read-tree', head if head else '--empty', env=idx_env, timeout=120)
        if code != 0:
            return {'status': 'error', 'error': 'read-tree failed: ' + err}

        # Inspect staged delta from a read-only copy of the live index
        stage_copy = str(tmp_path / 'live-stage-copy')
        stage_env = dict(idx_env, GIT_INDEX_FILE=stage_copy)
        live_index = Path(k.gout(wt, 'rev-parse', '--git-path', 'index'))
        if not live_index.is_absolute():
            live_index = wt / live_index
        if live_index.exists():
            shutil.copyfile(live_index, stage_copy)
        else:
            k.git(wt, 'read-tree', head if head else '--empty', env=stage_env, timeout=120)

        code, staged_raw, err = k.git(wt, 'ls-files', '--stage', '-z', env=stage_env, timeout=120)
        if code != 0:
            return {'status': 'error', 'error': 'staged inspect failed: ' + err}
        staged_entries: dict[str, tuple[str, str]] = {}
        submodules: set[str] = set()
        for row in staged_raw.split(b'\0'):
            if not row:
                continue
            info, raw_path = row.split(b'\t', 1)
            mode, oid, stage_num = info.split()
            if stage_num != b'0':
                return {'status': 'skipped', 'reason': 'unmerged-index'}
            name = os.fsdecode(raw_path)
            if mode == b'160000':
                submodules.add(name)
                continue
            if k.is_secret(name) or name in collisions:
                continue
            staged_entries[name] = (mode.decode('ascii'), oid.decode('ascii'))

        eligible = [n for n in eligible if n not in submodules]

        try:
            working_entries = {
                n: k.work_entry(wt, n, algorithm, work_sizes[n])
                for n in eligible
            }
        except (k.WorkingFileChanged, OSError) as e:
            return {'status': 'error', 'error': str(e)}

        changed_stage = {n: v for n, v in staged_entries.items() if baseline.get(n) != v}
        changed_work = {n: v for n, v in working_entries.items() if baseline.get(n) != v}

        # 3. Fail-closed gitleaks scan on staged delta and working delta
        scan_idx = str(tmp_path / 'scan-index')
        scan_env = dict(idx_env, GIT_INDEX_FILE=scan_idx)
        code, _, err = k.git(wt, 'read-tree', '--empty', env=scan_env, timeout=120)
        if code != 0:
            return {'status': 'error', 'error': err or 'scan read-tree failed'}
        scan_records = [
            mode.encode() + b' ' + oid.encode() + b'\t' + os.fsencode(name) + b'\0'
            for name, (mode, oid) in changed_stage.items()
        ]
        if scan_records:
            code, _, err = k.git(
                wt, 'update-index', '-z', '--index-info',
                env=scan_env, data=b''.join(scan_records), timeout=120,
            )
            if code != 0:
                return {'status': 'error', 'error': err or 'scan index stage failed'}

        try:
            stage_findings = k.scan_index(wt, scan_idx)
            work_findings = k.prescan_worktree(
                wt,
                list(changed_work),
                idx_env,
                skipped,
                write=True,
                expected=changed_work,
                algorithm=algorithm,
            )
        except k.WorkingFileChanged as e:
            return {'status': 'error', 'error': str(e)}
        except RuntimeError as e:
            return {'status': 'scan-unavailable', 'error': str(e)}

        findings: dict[str, set[str]] = collections.defaultdict(set)
        for match_map in (stage_findings, work_findings):
            for fname, rules in match_map.items():
                findings[fname].update(rules)

        for fname, rules in sorted(findings.items()):
            skipped.append({
                'path': k.nfc(fname),
                'reason': 'secret scan',
                'rules': sorted(rules),
                'bytes': work_sizes.get(fname, 0),
                'count': 1,
            })

        # Remove flagged paths, secret-named paths, and deleted tracked files from temp index
        to_remove: set[str] = set(findings.keys()) | deleted_working
        for base_name in baseline:
            if k.is_secret(base_name):
                to_remove.add(base_name)
        if to_remove:
            try:
                k.remove_index_paths(wt, idx_env, sorted(to_remove))
            except RuntimeError as e:
                return {'status': 'error', 'error': str(e)}

        # 4. Write tree from temp index
        code, tree_raw, err = k.git(wt, 'write-tree', env=idx_env, timeout=120)
        if code != 0:
            return {'status': 'error', 'error': 'write-tree failed: ' + err}
        tree_oid = tree_raw.decode('ascii').strip()

        if head is None:
            code_ls, idx_files, err_ls = k.git(wt, 'ls-files', '-z', env=idx_env, timeout=120)
            if code_ls != 0:
                return {'status': 'error', 'error': 'ls-files temp index failed: ' + err_ls}
            if not idx_files.strip(b'\0'):
                return {
                    'status': 'no-eligible-changes',
                    'reason': 'unborn HEAD with empty eligible tree',
                    'tree': tree_oid,
                    'skipped': skipped,
                }

        if head_tree and tree_oid == head_tree:
            return {
                'status': 'unchanged',
                'reason': 'nothing safe beyond HEAD',
                'tree': tree_oid,
                'skipped': skipped,
            }

        repo_name = _resolve_repo_name(wt)
        slug = sanitize_slug(repo_name, wt.name)

        # 5. Check existing wip/auto-save/<slug>-* latest tree for deduplication
        try:
            prev = _latest_autosave_ref(wt, slug)
        except RuntimeError as e:
            return {'status': 'error', 'error': str(e)}

        if prev is not None and prev[2] == tree_oid:
            return {
                'status': 'unchanged',
                'ref': prev[0],
                'commit': prev[1],
                'tree': tree_oid,
                'skipped': skipped,
            }

        # 6. Determine parent commit and create isolated commit-tree
        parent: str | None = head
        if prev is not None:
            prev_oid = prev[1]
            if head is None:
                parent = prev_oid
            else:
                anc_code, _, _ = k.git(wt, 'merge-base', '--is-ancestor', head, prev_oid)
                if anc_code == 0:
                    parent = prev_oid

        today_date = _kst_date_from_ts(now_ts)
        today_iso = today_date.isoformat()
        today_ymd = today_date.strftime('%Y%m%d')
        ref = f'{AUTOSAVE_REF_PREFIX}{slug}-{today_ymd}'
        if k.git(wt, 'check-ref-format', ref)[0] != 0:
            return {'status': 'error', 'error': f'invalid autosave ref format: {ref}'}

        # Never mutate a ref currently checked out in ANY worktree
        try:
            checked_out_refs = _checked_out_branch_refs(wt)
        except RuntimeError as e:
            return {'status': 'error', 'error': str(e)}
        if ref in checked_out_refs:
            return {
                'status': 'skipped-checked-out-autosave-ref',
                'reason': f'autosave ref is currently checked out: {ref}',
                'ref': ref,
                'tree': tree_oid,
                'skipped': skipped,
            }

        commit_msg = f'wip(auto-save): idle safety checkpoint ({wt.name}, {today_iso})'
        commit_args = ['-c', 'core.hooksPath=/dev/null', 'commit-tree', tree_oid]
        if parent:
            commit_args.extend(['-p', parent])
        commit_args.extend(['-m', commit_msg])
        code, commit_raw, err = k.git(wt, *commit_args, env=idx_env, timeout=120)
        if code != 0:
            return {'status': 'error', 'error': 'commit-tree failed: ' + err}
        commit_oid = commit_raw.decode('ascii').strip()

        # 7. Update ONLY refs/heads/wip/auto-save/<slug>-<YYYYMMDD>
        code, _, err = k.git(
            wt, '-c', 'core.hooksPath=/dev/null',
            'update-ref', '--no-deref', ref, commit_oid,
        )
        if code != 0:
            return {'status': 'error', 'error': 'update-ref failed: ' + err}

        # 8. Prune older refs/heads/wip/auto-save/<slug>-* keeping latest 7 only
        prefix = f'{AUTOSAVE_REF_PREFIX}{slug}-'
        code, refs_raw, err = k.git(wt, 'for-each-ref', '--format=%(refname) %(objectname)', AUTOSAVE_REF_PREFIX)
        pruned: list[str] = []
        if code == 0:
            try:
                prune_checked_out: set[str] | None = _checked_out_branch_refs(wt)
            except RuntimeError:
                prune_checked_out = None
            pattern = re.compile(re.escape(prefix) + r'\d{8}$')
            records = sorted(
                (line.split()[0], line.split()[1])
                for line in refs_raw.decode('ascii', 'replace').splitlines()
                if len(line.split()) == 2 and pattern.fullmatch(line.split()[0])
            )
            expired = records[:-MAX_AUTOSAVE_REFS] if len(records) > MAX_AUTOSAVE_REFS else []
            for old_ref, old_oid in expired:
                if not old_ref.startswith(AUTOSAVE_REF_PREFIX):
                    continue
                if prune_checked_out is None or old_ref in prune_checked_out:
                    continue
                p_code, _, _ = k.git(
                    wt, '-c', 'core.hooksPath=/dev/null',
                    'update-ref', '--no-deref', '-d', old_ref, old_oid,
                )
                if p_code == 0:
                    pruned.append(old_ref)

        return {
            'status': 'committed',
            'ref': ref,
            'commit': commit_oid,
            'tree': tree_oid,
            'parent': parent,
            'skipped': skipped,
            'pruned': pruned,
        }


def run_auto_commit(
    worktrees: list[Path | str] | None = None,
    root: Path | str = k.ROOT,
    state_dir: Path | str = k.STATE,
    active_path: Path | str = roles.DEFAULT_ACTIVE_JSON,
    nudge_hours: float = 24,
    autosave_hours: float = 72,
    dry_run: bool = True,
    apply: bool = False,
    nudge: bool = False,
    now: float | int | dt.datetime | None = None,
    hc_bin: Any = 'hc',
    lsof_bin: Any = 'lsof',
) -> dict[str, Any]:
    """Run the 3-tier autonomous idle-commit engine across worktrees."""
    state_root = Path(state_dir)
    now_ts = _now_ts(now)
    wt_paths = [Path(p) for p in worktrees] if worktrees is not None else k.inventory(Path(root))

    # Detect shared metadata across all inspected worktrees
    meta_counts = collections.Counter(
        str(k.metadata(p))
        for p in wt_paths
        if not p.is_symlink() and k.metadata(p) is not None
    )
    shared_meta = {m for m, c in meta_counts.items() if c > 1}

    keeper_state = _load_json_dict(state_root / 'state.json')
    nudge_state_file = state_root / 'auto-commit-state.json'
    nudge_state = _load_json_dict(nudge_state_file)
    nudge_state_dirty = False

    excludes = k.snapshot_excludes(state_root / 'config.json') if (state_root / 'config.json').is_file() else []

    hc_ok, live_cwds, hc_err = _load_live_herdr_cwds(hc_bin=hc_bin)

    results: list[dict[str, Any]] = []
    for wt in wt_paths:
        item: dict[str, Any] = {
            'path': str(wt),
            'name': wt.name,
            'tier': 0,
            'status': 'skipped',
            'reason': '',
            'idle_hours': 0.0,
            'changes': 0,
        }

        # Guard 3: Valid git metadata
        meta_ok, meta_reason = _validate_worktree_metadata(wt, shared_meta)
        if not meta_ok:
            item['status'] = 'skipped'
            item['reason'] = meta_reason
            results.append(item)
            continue

        # Cleanliness check
        code, status_raw, status_err = k.git(
            wt, 'status', '--porcelain=v1', '-z', '--untracked-files=all', timeout=120
        )
        if code != 0:
            item['status'] = 'error'
            item['reason'] = f'git status failed: {status_err or code}'
            results.append(item)
            continue

        entries = _parse_porcelain_z(status_raw)
        if not entries:
            item['status'] = 'clean'
            item['reason'] = 'working tree clean'
            results.append(item)
            continue

        item['changes'] = len(entries)
        change_sig = _compute_change_signature(wt, status_raw, entries)
        item['change_signature'] = change_sig
        idle_hours = _measure_idle_hours(wt, entries, keeper_state, now_ts)
        item['idle_hours'] = idle_hours

        # Guard 1: lsof +D must be empty (fail closed on error)
        lsof_ok, lsof_reason = _check_lsof_empty(wt, lsof_bin=lsof_bin)
        if not lsof_ok:
            item['status'] = 'skipped'
            item['reason'] = lsof_reason
            results.append(item)
            continue

        # Guard 2: Active Herdr terminal check (fail closed if hc errors when apply=True or nudge=True)
        if not hc_ok:
            if apply or nudge:
                item['status'] = 'skipped'
                item['reason'] = hc_err
                results.append(item)
                continue
            item['hc_warning'] = hc_err
        elif _cwd_inside_worktree(wt, live_cwds):
            item['status'] = 'skipped'
            item['reason'] = 'active herdr terminal in worktree'
            results.append(item)
            continue

        # Owner resolution
        raw_owner = k.owner_for(wt).get('owner')
        owner_info = roles.resolve_owner(raw_owner, active_path=active_path)
        item['owner'] = owner_info

        owner_unresolvable_or_dead = not owner_info.get('resolved')
        if not owner_unresolvable_or_dead and owner_info.get('address') and hc_ok:
            if _is_terminal_dead(owner_info['address'], hc_bin=hc_bin):
                owner_unresolvable_or_dead = True

        # Tier classification
        is_tier3 = (idle_hours >= autosave_hours) or (
            owner_unresolvable_or_dead and idle_hours >= nudge_hours
        )
        is_tier2 = (not is_tier3) and (nudge_hours <= idle_hours < autosave_hours)

        if is_tier3:
            item['tier'] = 3
            if apply and not dry_run:
                commit_res = create_isolated_autosave_commit(wt, now_ts=now_ts, exclude=excludes)
                item.update(commit_res)
            else:
                item['status'] = 'eligible-autosave'
                item['reason'] = 'dry-run' if dry_run else 'apply not enabled'
        elif is_tier2:
            item['tier'] = 2
            if nudge and not dry_run:
                addr = owner_info.get('address')
                key = k.nfc(str(wt))
                prev = nudge_state.get(key)
                if (
                    isinstance(prev, dict)
                    and prev.get('change_signature') == change_sig
                    and (now_ts - float(prev.get('nudge_ts', 0))) < 86400.0
                ):
                    item['status'] = 'nudge-deduped'
                    item['reason'] = 'already nudged within 24h for same changes'
                elif not addr:
                    item['status'] = 'nudge-deferred'
                    item['reason'] = 'owner address unresolved'
                else:
                    safe, safe_reason = roles.is_pane_safe_to_send(addr, hc_bin=hc_bin)
                    if not safe:
                        item['status'] = 'nudge-deferred'
                        item['reason'] = safe_reason
                    else:
                        msg = (
                            f'[worktree-keeper] 유휴 미커밋 작업폴더 안내: `{wt.name}` '
                            f'({int(idle_hours)}시간 유휴, 변경 {len(entries)}건). '
                            f'작업 중이 아니면 커밋 또는 정리해 주세요.'
                        )
                        prefix = roles._cmd_prefix(hc_bin)
                        s_code, _, s_err = roles._run_cmd([*prefix, 'send', addr, msg], timeout=15)
                        if s_code == 0:
                            item['status'] = 'nudged'
                            item['nudge_target'] = addr
                            nudge_state[key] = {
                                'change_signature': change_sig,
                                'nudge_ts': now_ts,
                                'nudge_at': k.iso(),
                                'target': addr,
                            }
                            nudge_state_dirty = True
                        else:
                            item['status'] = 'nudge-error'
                            item['reason'] = s_err or f'hc send exited {s_code}'
            else:
                item['status'] = 'eligible-nudge'
                item['reason'] = 'dry-run' if dry_run else 'nudge not enabled'
        else:
            item['tier'] = 1
            item['status'] = 'active-idle'
            item['reason'] = f'below nudge threshold ({nudge_hours}h)'

        results.append(item)

    if nudge_state_dirty and not dry_run:
        k.atomic_json(nudge_state_file, nudge_state)

    summary = {
        'timestamp': k.iso(),
        'dry_run': dry_run,
        'apply': apply,
        'nudge': nudge,
        'nudge_hours': nudge_hours,
        'autosave_hours': autosave_hours,
        'counts': dict(collections.Counter(r['status'] for r in results)),
        'results': results,
    }
    if not dry_run:
        k.atomic_json(state_root / 'auto-commit-latest.json', summary)
    return summary
