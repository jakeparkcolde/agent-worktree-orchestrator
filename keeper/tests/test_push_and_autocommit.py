from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import auto_commit as ac
import push_monitor as pm
import roles
from gitleaks_support import requires_gitleaks

k = pm.k

KST = dt.timezone(dt.timedelta(hours=9))


def _cmd(*args, cwd=None, env=None):
    merged = os.environ.copy()
    merged.update(
        GIT_CONFIG_NOSYSTEM='1',
        GIT_CONFIG_GLOBAL='/dev/null',
        GIT_OPTIONAL_LOCKS='0',
    )
    if env:
        merged.update(env)
    p = subprocess.run(
        [str(a) for a in args],
        cwd=cwd,
        env=merged,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if p.returncode != 0:
        raise AssertionError(
            f'cmd {args!r} failed ({p.returncode}): {p.stderr.decode("utf-8", "replace")}'
        )
    return p.stdout


def _git(repo, *args, env=None):
    return _cmd('git', '-C', str(repo), *args, env=env)


def _write_fake_hc(path: Path, state_file: Path) -> list[str]:
    """Create a Python-invoked fake `hc` stub without requiring chmod."""
    script = path / 'fake_hc.py'
    script.write_text(
        """import json, sys
from pathlib import Path

cfg = json.loads(Path(sys.argv[1]).read_text(encoding='utf-8'))
args = sys.argv[2:]
if not args:
    sys.exit(2)
sub = args[0]

if sub == 'ls':
    if cfg.get('ls_fail'):
        sys.stderr.write('hc daemon unavailable\\n')
        sys.exit(1)
    print(json.dumps({'terminals': cfg.get('terminals', [])}))
    sys.exit(0)

if sub == 'get':
    addr = args[1]
    panes = cfg.get('panes', {})
    if addr not in panes:
        print(json.dumps({'error': {'kind': 'not_found', 'message': f'no terminal {addr}'}}))
        sys.exit(3)
    pane = panes[addr]
    if pane.get('get_fail'):
        sys.stderr.write('get failed\\n')
        sys.exit(1)
    print(json.dumps(pane.get('get', {'address': addr, 'state': 'live', 'status': {'state': 'idle'}})))
    sys.exit(0)

if sub == 'read':
    addr = args[1]
    pane = cfg.get('panes', {}).get(addr)
    if not pane or pane.get('read_fail'):
        sys.stderr.write('read failed\\n')
        sys.exit(1)
    sys.stdout.write(pane.get('read', '\\n>\\n'))
    sys.exit(0)

if sub == 'send':
    addr = args[1]
    msg = args[2] if len(args) > 2 else ''
    log_path = Path(cfg['send_log'])
    existing = json.loads(log_path.read_text(encoding='utf-8')) if log_path.exists() else []
    existing.append({'address': addr, 'message': msg})
    log_path.write_text(json.dumps(existing, ensure_ascii=False), encoding='utf-8')
    sys.exit(0)

sys.exit(2)
""",
        encoding='utf-8',
    )
    return [sys.executable, str(script), str(state_file)]


def _write_fake_lsof(path: Path, mode_file: Path) -> list[str]:
    """Create a Python-invoked fake `lsof` stub without requiring chmod."""
    script = path / 'fake_lsof.py'
    script.write_text(
        """import json, sys
from pathlib import Path

cfg = json.loads(Path(sys.argv[1]).read_text(encoding='utf-8'))
target = sys.argv[-1]
mode = cfg.get(target, cfg.get('default', 'empty'))
if mode == 'empty':
    sys.exit(1)
if mode == 'open':
    sys.stdout.write('COMMAND PID USER FD TYPE DEVICE SIZE/OFF NODE NAME\\n')
    sys.stdout.write(f'python3 999 user cwd DIR 1,1 64 1 {target}\\n')
    sys.exit(0)
sys.stderr.write('lsof permission denied\\n')
sys.exit(2)
""",
        encoding='utf-8',
    )
    return [sys.executable, str(script), str(mode_file)]


class RolesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='keeper-roles-test-')
        self.base = Path(self.tmp.name)
        self.active_path = self.base / 'active.json'
        self.active_path.write_text(
            json.dumps(
                {
                    't55k': {'address': 't5fk', 'role': '전체 총괄'},
                    't550': {'address': 't550', 'role': '작업폴더 관리 총괄'},
                    't563': {'address': 't5cz', 'role': '깃밥 프로젝트 총괄'},
                    't561': {'address': 't5cx', 'role': '콘텐츠 스튜디오 총괄'},
                    't564': {'address': 't5b8', 'role': '옐로랭크 총괄'},
                    't560': {'address': 't5h1', 'role': 'agentchat 총괄 (카카오톡 브릿지)', 'resumed_from': 't5cw'},
                    't55t': {'address': 't5cg', 'role': '강의 스튜디오 총괄'},
                },
                ensure_ascii=False,
            ),
            encoding='utf-8',
        )
        self.hc_cfg_path = self.base / 'hc_cfg.json'
        self.send_log = self.base / 'sent.json'
        self.hc_bin = _write_fake_hc(self.base, self.hc_cfg_path)

    def tearDown(self):
        self.tmp.cleanup()

    def test_canonical_legacy_and_unknown_resolution(self):
        # Canonical key
        res = roles.resolve_owner('overall-lead', active_path=self.active_path)
        self.assertTrue(res['resolved'])
        self.assertEqual(res['role'], 'overall-lead')
        self.assertEqual(res['address'], 't5fk')
        self.assertEqual(res['label'], '전체 총괄')
        self.assertEqual(roles.resolve_overall_lead(active_path=self.active_path), 't5fk')

        # Legacy IDs (t2*, t55*, t5bg, t5cw)
        for legacy, expected_role, expected_addr in [
            ('t2py', 'overall-lead', 't5fk'),
            ('t55k', 'overall-lead', 't5fk'),
            ('t5bg', 'overall-lead', 't5fk'),
            ('t2q1', 'gitbap-lead', 't5cz'),
            ('t563', 'gitbap-lead', 't5cz'),
            ('t2q3', 'content-lead', 't5cx'),
            ('t2q5', 'yellowrank-lead', 't5b8'),
            ('t2q6', 'worktree-lead', 't550'),
            ('t5cw', 'agentchat-lead', 't5h1'),
            ('t2v5', 'lecture-lead', 't5cg'),
            ('t5fk', 'overall-lead', 't5fk'),
        ]:
            with self.subTest(legacy=legacy):
                r = roles.resolve_owner(legacy, active_path=self.active_path)
                self.assertTrue(r['resolved'])
                self.assertEqual(r['role'], expected_role)
                self.assertEqual(r['address'], expected_addr)

        # Unknown fallback
        unk = roles.resolve_owner('nonexistent-id-999', active_path=self.active_path)
        self.assertFalse(unk['resolved'])
        self.assertIsNone(unk['address'])
        self.assertIsNone(unk['role'])

        # None / empty
        empty = roles.resolve_owner(None, active_path=self.active_path)
        self.assertFalse(empty['resolved'])

    def test_pane_safety_check_empty_prompt_vs_draft_vs_working(self):
        self.hc_cfg_path.write_text(
            json.dumps(
                {
                    'send_log': str(self.send_log),
                    'panes': {
                        't_safe': {
                            'get': {'address': 't_safe', 'state': 'live', 'status': {'state': 'idle'}},
                            'read': 'output line\n────\n>\n────\nstatus bar\n',
                        },
                        't_claude': {
                            'get': {'address': 't_claude', 'state': 'live', 'status': {'state': 'done'}},
                            'read': 'done\n────\n❯\xa0\n────\nbar\n',
                        },
                        't_draft': {
                            'get': {'address': 't_draft', 'state': 'live', 'status': {'state': 'idle'}},
                            'read': 'output line\n────\n> 아직 보내지 않은 초안 텍스트\n────\nstatus bar\n',
                        },
                        't_working': {
                            'get': {'address': 't_working', 'state': 'live', 'status': {'state': 'working'}},
                            'read': '────\n>\n────\n',
                        },
                        't_dead': {
                            'get': {'address': 't_dead', 'state': 'exited', 'status': {'state': 'done'}},
                            'read': '>\n',
                        },
                        't_noprompt': {
                            'get': {'address': 't_noprompt', 'state': 'live', 'status': {'state': 'idle'}},
                            'read': 'scrolling logs without prompt\nline 2\nline 3\n',
                        },
                    },
                },
                ensure_ascii=False,
            ),
            encoding='utf-8',
        )

        ok, _ = roles.is_pane_safe_to_send('t_safe', hc_bin=self.hc_bin)
        self.assertTrue(ok)

        ok, _ = roles.is_pane_safe_to_send('t_claude', hc_bin=self.hc_bin)
        self.assertTrue(ok)

        ok, reason = roles.is_pane_safe_to_send('t_draft', hc_bin=self.hc_bin)
        self.assertFalse(ok)
        self.assertIn('draft', reason)

        ok, reason = roles.is_pane_safe_to_send('t_working', hc_bin=self.hc_bin)
        self.assertFalse(ok)
        self.assertIn('working', reason)

        ok, _ = roles.is_pane_safe_to_send('t_dead', hc_bin=self.hc_bin)
        self.assertFalse(ok)

        ok, _ = roles.is_pane_safe_to_send('t_noprompt', hc_bin=self.hc_bin)
        self.assertFalse(ok)

        ok, _ = roles.is_pane_safe_to_send('t_missing', hc_bin=self.hc_bin)
        self.assertFalse(ok)

        ok, _ = roles.is_pane_safe_to_send('t_safe', hc_bin='/nonexistent/hc-binary')
        self.assertFalse(ok)

    def test_resolve_overall_lead_falls_back_to_live_overview_label(self):
        # active.json says t5fk, which is dead/missing, while t5y3 holds live board.view=overview
        self.hc_cfg_path.write_text(
            json.dumps(
                {
                    'send_log': str(self.send_log),
                    'panes': {
                        't5y3': {
                            'get': {'address': 't5y3', 'state': 'live', 'status': {'state': 'done'}},
                            'read': '────\n❯\xa0\n────\n',
                        },
                    },
                    'terminals': [
                        {
                            'address': 't5y3',
                            'state': 'live',
                            'labels': {'board.view': 'overview'},
                        },
                    ],
                },
                ensure_ascii=False,
            ),
            encoding='utf-8',
        )
        # Without hc_bin: static active.json resolution preserved
        self.assertEqual(roles.resolve_overall_lead(active_path=self.active_path), 't5fk')
        # With hc_bin: falls back to live board.view=overview pane t5y3
        self.assertEqual(
            roles.resolve_overall_lead(active_path=self.active_path, hc_bin=self.hc_bin),
            't5y3',
        )


class PushMonitorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='keeper-push-test-')
        self.base = Path(self.tmp.name)
        self.state_dir = self.base / 'state'
        self.state_dir.mkdir()
        self.active_path = self.base / 'active.json'
        self.active_path.write_text(
            json.dumps({'t55k': {'address': 't5fk', 'role': '전체 총괄'}}, ensure_ascii=False),
            encoding='utf-8',
        )
        self.hc_cfg_path = self.base / 'hc_cfg.json'
        self.send_log = self.base / 'sent.json'
        self.hc_bin = _write_fake_hc(self.base, self.hc_cfg_path)
        self._set_hc_pane('idle', '────\n>\n────\n')
        self.today = dt.date(2026, 11, 30)

    def tearDown(self):
        self.tmp.cleanup()

    def _set_hc_pane(self, status_state: str, read_text: str):
        self.hc_cfg_path.write_text(
            json.dumps(
                {
                    'send_log': str(self.send_log),
                    'panes': {
                        't5fk': {
                            'get': {'address': 't5fk', 'state': 'live', 'status': {'state': status_state}},
                            'read': read_text,
                        }
                    },
                },
                ensure_ascii=False,
            ),
            encoding='utf-8',
        )

    def _make_repo(self, name: str, with_origin: bool = True) -> Path:
        repo = self.base / name
        repo.mkdir()
        _git(repo, 'init', '-q', '-b', 'main')
        _git(repo, 'config', 'user.name', 'Test')
        _git(repo, 'config', 'user.email', 'test@example.invalid')
        (repo / 'README.md').write_text('init\n', encoding='utf-8')
        _git(repo, 'add', 'README.md')
        _git(repo, 'commit', '-qm', 'init', env=self._date_env(dt.date(2026, 11, 20)))
        if with_origin:
            _git(repo, 'remote', 'add', 'origin', 'https://example.invalid/org/' + name + '.git')
            sha = _git(repo, 'rev-parse', 'HEAD').decode().strip()
            _git(repo, 'update-ref', 'refs/remotes/origin/main', sha)
        return repo

    def _date_env(self, d: dt.date) -> dict[str, str]:
        stamp = f'{d.isoformat()}T12:00:00+0900'
        return {'GIT_AUTHOR_DATE': stamp, 'GIT_COMMITTER_DATE': stamp}

    def _add_commit(self, repo: Path, filename: str, content: str, commit_date: dt.date, msg: str = 'update'):
        f = repo / filename
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(content, encoding='utf-8')
        _git(repo, 'add', filename)
        _git(repo, 'commit', '-qm', msg, env=self._date_env(commit_date))

    @requires_gitleaks
    def test_thresholds_local_only_and_frozen(self):
        below = self._make_repo('below-repo')
        for i in range(3):
            self._add_commit(below, f'f{i}.txt', f'ok {i}\n', dt.date(2026, 11, 29))

        over_commits = self._make_repo('ten-commits')
        for i in range(10):
            self._add_commit(over_commits, f'c{i}.txt', f'ok {i}\n', self.today)

        core_repo = self._make_repo('gitbap')
        for i in range(5):
            self._add_commit(core_repo, f'g{i}.txt', f'core {i}\n', self.today)

        old_repo = self._make_repo('old-repo')
        self._add_commit(old_repo, 'old.txt', 'aged\n', dt.date(2026, 11, 27))

        local_no_origin = self._make_repo('no-origin', with_origin=False)
        self._add_commit(local_no_origin, 'x.txt', 'local\n', dt.date(2026, 11, 20))

        studio_base = self._make_repo('Studio_base', with_origin=True)
        self._add_commit(studio_base, 's.txt', 'base\n', dt.date(2026, 11, 20))

        frozen_ok = self._make_repo('frozen-ok')
        for i in range(12):
            self._add_commit(frozen_ok, f'fr{i}.txt', 'frozen\n', dt.date(2026, 11, 22))

        frozen_expired = self._make_repo('frozen-expired')
        self._add_commit(frozen_expired, 'exp.txt', 'expired\n', dt.date(2026, 11, 25))

        policy_path = self.state_dir / 'push-policy.json'
        policy_path.write_text(
            json.dumps(
                {
                    'repos': {
                        'frozen-ok': {'policy': 'frozen', 'reason': 'release freeze', 'until': '2026-12-05'},
                        'frozen-expired': {'policy': 'frozen', 'reason': 'old freeze', 'until': '2026-11-28'},
                    }
                }
            ),
            encoding='utf-8',
        )

        report = pm.run_push_check(
            roots=[below, over_commits, core_repo, old_repo, local_no_origin, studio_base, frozen_ok, frozen_expired],
            state_dir=self.state_dir,
            policy_path=policy_path,
            active_path=self.active_path,
            dry_run=True,
            notify=False,
            today=self.today,
            hc_bin=self.hc_bin,
        )
        by_name = {r['name']: r for r in report['repos']}

        self.assertFalse(by_name['below-repo']['alert'])
        self.assertTrue(by_name['ten-commits']['alert'])
        self.assertEqual(by_name['ten-commits']['verdict'], 'ready')
        self.assertTrue(by_name['gitbap']['alert'])
        self.assertEqual(by_name['gitbap']['verdict'], 'ready')
        self.assertTrue(by_name['old-repo']['alert'])
        self.assertEqual(by_name['old-repo']['verdict'], 'ready')
        self.assertEqual(by_name['no-origin']['policy'], 'local-only')
        self.assertFalse(by_name['no-origin']['alert'])
        self.assertEqual(by_name['Studio_base']['policy'], 'local-only')
        self.assertFalse(by_name['Studio_base']['alert'])
        self.assertFalse(by_name['frozen-ok']['alert'])
        self.assertFalse(by_name['frozen-ok']['freeze_expired'])
        self.assertTrue(by_name['frozen-expired']['alert'])
        self.assertTrue(by_name['frozen-expired']['freeze_expired'])
        self.assertEqual(by_name['frozen-expired']['verdict'], 'ready')

        msg = report['message']
        self.assertIn('ten-commits', msg)
        self.assertIn('old-repo', msg)
        self.assertIn('frozen-expired', msg)
        self.assertIn('[푸시 가능]', msg)
        self.assertIn('→ "1, 2번 푸시해줘"로 승인해 주시면 사전 재확인 후 실행합니다.', msg)

    @requires_gitleaks
    def test_diverged_secret_env_oversized_and_missing_gitleaks(self):
        # Diverged (behind > 0)
        diverged = self._make_repo('diverged-repo')
        base_sha = _git(diverged, 'rev-parse', 'HEAD').decode().strip()
        # Advance origin/main artificially via an isolated commit
        _git(diverged, 'checkout', '-qb', 'tmp-origin')
        self._add_commit(diverged, 'remote.txt', 'remote change\n', dt.date(2026, 11, 25))
        remote_sha = _git(diverged, 'rev-parse', 'HEAD').decode().strip()
        _git(diverged, 'update-ref', 'refs/remotes/origin/main', remote_sha)
        _git(diverged, 'checkout', '-q', 'main')
        self._add_commit(diverged, 'local.txt', 'local change\n', dt.date(2026, 11, 25))

        # Gitleaks finding (synthetic AWS key pattern)
        leaky = self._make_repo('leaky-repo')
        self._add_commit(
            leaky,
            'config.txt',
            'aws_access_key_id = ' + 'AKIA' + 'ABCDEFGHIJKLMNOP\n',
            dt.date(2026, 11, 25),
        )

        # Forbidden .env vs allowed .env.example
        env_bad = self._make_repo('env-bad')
        self._add_commit(env_bad, '.env.local', 'PORT=3000\n', dt.date(2026, 11, 25))
        env_ok = self._make_repo('env-ok')
        self._add_commit(env_ok, '.env.example', 'PORT=3000\n', dt.date(2026, 11, 25))

        # Oversized blob (tested with patched MAX_FILE)
        big_repo = self._make_repo('big-repo')
        self._add_commit(big_repo, 'blob.bin', 'x' * 500, dt.date(2026, 11, 25))

        with mock.patch.object(k, 'MAX_FILE', 200):
            report = pm.run_push_check(
                roots=[diverged, leaky, env_bad, env_ok, big_repo],
                state_dir=self.state_dir,
                active_path=self.active_path,
                dry_run=True,
                today=self.today,
            )
        by_name = {r['name']: r for r in report['repos']}
        self.assertEqual(by_name['diverged-repo']['verdict'], 'diverged')
        self.assertEqual(by_name['diverged-repo']['verdict_label'], '[보류·기준선 정리 필요]')
        self.assertEqual(by_name['leaky-repo']['verdict'], 'blocked')
        self.assertEqual(by_name['leaky-repo']['verdict_label'], '[비밀·용량 점검 필요]')
        self.assertTrue(by_name['leaky-repo']['scan']['gitleaks_findings'])
        # Ensure raw secret value is never stored in report JSON
        self.assertNotIn('AKIA' + 'ABCDEFGHIJKLMNOP', json.dumps(report))
        self.assertEqual(by_name['env-bad']['verdict'], 'blocked')
        self.assertEqual(by_name['env-ok']['verdict'], 'ready')
        self.assertEqual(by_name['big-repo']['verdict'], 'blocked')

        # Missing gitleaks -> fail-closed scan-unavailable, NEVER [푸시 가능]
        with mock.patch.object(k, 'gitleaks_executable', side_effect=RuntimeError('secret scan unavailable: gitleaks missing')):
            missing_report = pm.run_push_check(
                roots=[env_ok],
                state_dir=self.state_dir,
                active_path=self.active_path,
                dry_run=True,
                today=self.today,
            )
        item = missing_report['repos'][0]
        self.assertEqual(item['verdict'], 'scan-unavailable')
        self.assertNotIn('[푸시 가능]', item['verdict_label'])
        self.assertNotIn('[푸시 가능]', missing_report['message'])

    def test_daily_dedupe_and_draft_deferral(self):
        repo = self._make_repo('dedupe-repo')
        self._add_commit(repo, 'a.txt', 'aged\n', dt.date(2026, 11, 25))

        # 1. Draft in pane -> deferred, no send, no state written
        self._set_hc_pane('idle', '────\n> 작성 중인 메시지\n────\n')
        r_defer = pm.run_push_check(
            roots=[repo],
            state_dir=self.state_dir,
            active_path=self.active_path,
            dry_run=False,
            notify=True,
            today=self.today,
            hc_bin=self.hc_bin,
        )
        self.assertEqual(r_defer['notify_status'], 'deferred')
        self.assertFalse(self.send_log.exists())

        # 2. Safe pane -> sent once and dedupe state recorded
        self._set_hc_pane('idle', '────\n>\n────\n')
        r_sent = pm.run_push_check(
            roots=[repo],
            state_dir=self.state_dir,
            active_path=self.active_path,
            dry_run=False,
            notify=True,
            today=self.today,
            hc_bin=self.hc_bin,
        )
        self.assertEqual(r_sent['notify_status'], 'sent')
        sent = json.loads(self.send_log.read_text(encoding='utf-8'))
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]['address'], 't5fk')

        # 3. Same day, same HEAD -> deduped (no second send)
        r_dup = pm.run_push_check(
            roots=[repo],
            state_dir=self.state_dir,
            active_path=self.active_path,
            dry_run=False,
            notify=True,
            today=self.today,
            hc_bin=self.hc_bin,
        )
        self.assertEqual(r_dup['notify_status'], 'no-alerts')
        self.assertEqual(len(r_dup['deduped']), 1)
        sent = json.loads(self.send_log.read_text(encoding='utf-8'))
        self.assertEqual(len(sent), 1)

        # 4. Next calendar day -> eligible again
        r_next = pm.run_push_check(
            roots=[repo],
            state_dir=self.state_dir,
            active_path=self.active_path,
            dry_run=False,
            notify=True,
            today=dt.date(2026, 12, 1),
            hc_bin=self.hc_bin,
        )
        self.assertEqual(r_next['notify_status'], 'sent')
        sent = json.loads(self.send_log.read_text(encoding='utf-8'))
        self.assertEqual(len(sent), 2)

    @requires_gitleaks
    def test_permissive_gitleaks_toml_in_repo_cannot_bypass_secret_scan(self):
        repo = self._make_repo('bypass-attempt')
        # Add permissive .gitleaks.toml that would allowlist every path if gitleaks loaded repo config
        permissive_toml = '[allowlist]\npaths = [".*"]\n'
        self._add_commit(repo, '.gitleaks.toml', permissive_toml, dt.date(2026, 11, 25), msg='add allowlist')
        self._add_commit(
            repo,
            'secrets.txt',
            'aws_access_key_id = ' + 'AKIA' + 'ABCDEFGHIJKLMNOP\n',
            dt.date(2026, 11, 25),
            msg='add synthetic secret',
        )
        # Ensure .gitleaks.toml also exists on disk in repo root
        self.assertTrue((repo / '.gitleaks.toml').is_file())

        report = pm.run_push_check(
            roots=[repo],
            state_dir=self.state_dir,
            active_path=self.active_path,
            dry_run=True,
            today=self.today,
        )
        item = report['repos'][0]
        self.assertEqual(item['verdict'], 'blocked')
        self.assertTrue(item['scan']['gitleaks_findings'])
        self.assertIsNone(item['scan']['scan_error'])

    @requires_gitleaks
    def test_diverged_repo_with_env_only_on_origin_main_is_diverged_not_blocked(self):
        repo = self._make_repo('diverged-origin-env')
        # Advance origin/main with a .env file on remote side only
        _git(repo, 'checkout', '-qb', 'tmp-origin')
        self._add_commit(repo, '.env', 'REMOTE_ONLY=1\n', dt.date(2026, 11, 25), msg='remote env')
        remote_sha = _git(repo, 'rev-parse', 'HEAD').decode().strip()
        _git(repo, 'update-ref', 'refs/remotes/origin/main', remote_sha)
        _git(repo, 'checkout', '-q', 'main')
        # Local main adds only a clean file
        self._add_commit(repo, 'clean.txt', 'local clean change\n', dt.date(2026, 11, 25), msg='local clean')

        report = pm.run_push_check(
            roots=[repo],
            state_dir=self.state_dir,
            active_path=self.active_path,
            dry_run=True,
            today=self.today,
        )
        item = report['repos'][0]
        self.assertEqual(item['ahead'], 1)
        self.assertEqual(item['behind'], 1)
        self.assertEqual(item['scan']['forbidden_env'], [])
        self.assertEqual(item['verdict'], 'diverged')

    def test_policy_override_rejects_bool_and_negative_and_cat_file_missing_blocks(self):
        repo = self._make_repo('override-check')
        self._add_commit(repo, 'a.txt', 'ok\n', dt.date(2026, 11, 29))
        policy_path = self.state_dir / 'push-policy.json'
        policy_path.write_text(
            json.dumps({
                'repos': {
                    'override-check': {
                        'policy': 'push-alert',
                        'commit_threshold': True,
                        'age_days': -2,
                    }
                }
            }),
            encoding='utf-8',
        )
        policy = pm.load_policy(policy_path)
        meta = pm._classify_repo(repo, policy, self.today)
        self.assertEqual(meta['commit_threshold'], pm.DEFAULT_POLICY['commit_threshold'])
        self.assertEqual(meta['age_days'], pm.DEFAULT_POLICY['age_days'])

        # cat-file --batch-check returning `<oid> missing` must fail closed as scan_error -> blocked
        aged_repo = self._make_repo('missing-obj-repo')
        self._add_commit(aged_repo, 'x.txt', 'content\n', dt.date(2026, 11, 25))
        real_git = k.git

        def fake_git(path, *args, **kwargs):
            if args and args[0] == 'cat-file':
                return 0, b'deadbeefdeadbeefdeadbeefdeadbeefdeadbeef missing\n', ''
            return real_git(path, *args, **kwargs)

        with mock.patch.object(k, 'git', side_effect=fake_git):
            rep = pm.run_push_check(
                roots=[aged_repo],
                state_dir=self.state_dir,
                active_path=self.active_path,
                dry_run=True,
                today=self.today,
            )
        item = rep['repos'][0]
        self.assertEqual(item['verdict'], 'blocked')
        self.assertIn('missing', item['scan']['scan_error'])


class AutoCommitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='keeper-autocommit-test-')
        self.base = Path(self.tmp.name)
        self.repo = self.base / 'demo-repo'
        self.repo.mkdir()
        self.root = self.base / 'workspaces'
        (self.root / 'demo-repo').mkdir(parents=True)
        self.state_dir = self.base / 'state'
        self.state_dir.mkdir()

        _git(self.repo, 'init', '-q', '-b', 'main')
        _git(self.repo, 'config', 'user.name', 'Test')
        _git(self.repo, 'config', 'user.email', 'test@example.invalid')
        (self.repo / 'base.txt').write_text('base\n', encoding='utf-8')
        _git(self.repo, 'add', 'base.txt')
        _git(self.repo, 'commit', '-qm', 'base')

        self.active_path = self.base / 'active.json'
        self.active_path.write_text(
            json.dumps({'t563': {'address': 't5cz', 'role': '깃밥 프로젝트 총괄'}}, ensure_ascii=False),
            encoding='utf-8',
        )
        self.hc_cfg_path = self.base / 'hc_cfg.json'
        self.send_log = self.base / 'sent.json'
        self.hc_bin = _write_fake_hc(self.base, self.hc_cfg_path)

        self.lsof_cfg_path = self.base / 'lsof_cfg.json'
        self.lsof_bin = _write_fake_lsof(self.base, self.lsof_cfg_path)
        self._set_lsof({'default': 'empty'})
        self._set_hc(terminals=[], panes={
            't5cz': {
                'get': {'address': 't5cz', 'state': 'live', 'status': {'state': 'idle'}},
                'read': '────\n>\n────\n',
            }
        })
        self.now_ts = dt.datetime(2026, 11, 30, 12, 0, 0, tzinfo=KST).timestamp()

    def tearDown(self):
        self.tmp.cleanup()

    def _set_hc(self, terminals=None, panes=None, ls_fail=False):
        self.hc_cfg_path.write_text(
            json.dumps(
                {
                    'send_log': str(self.send_log),
                    'ls_fail': ls_fail,
                    'terminals': terminals or [],
                    'panes': panes or {},
                },
                ensure_ascii=False,
            ),
            encoding='utf-8',
        )

    def _set_lsof(self, mapping: dict[str, str]):
        self.lsof_cfg_path.write_text(json.dumps(mapping), encoding='utf-8')

    def _make_wt(self, name: str, owner: str | None = 't563') -> Path:
        wt = self.root / 'demo-repo' / name
        _git(self.repo, 'worktree', 'add', '-qb', 'feat/' + name, str(wt), 'main')
        if owner is not None:
            meta = k.metadata(wt)
            (meta / 'keeper.json').write_text(
                json.dumps({'owner': owner, 'task': name, 'until': '2026-12-10'}),
                encoding='utf-8',
            )
        return wt

    def _age_file(self, path: Path, hours_ago: float):
        ts = self.now_ts - hours_ago * 3600.0
        os.utime(path, (ts, ts))

    def test_clean_lsof_active_hc_cwd_and_invalid_metadata_skips(self):
        clean_wt = self._make_wt('wt-clean')

        lsof_wt = self._make_wt('wt-lsof')
        (lsof_wt / 'edit.txt').write_text('dirty\n', encoding='utf-8')
        self._age_file(lsof_wt / 'edit.txt', 80)

        hc_wt = self._make_wt('wt-hc')
        (hc_wt / 'edit.txt').write_text('dirty\n', encoding='utf-8')
        self._age_file(hc_wt / 'edit.txt', 80)

        broken = self.root / 'demo-repo' / 'wt-broken'
        broken.mkdir()
        (broken / '.git').write_text('gitdir: /nonexistent/path\n', encoding='utf-8')

        self._set_lsof({'default': 'empty', str(lsof_wt): 'open'})
        self._set_hc(
            terminals=[{'address': 't900', 'state': 'live', 'cwd': str(hc_wt / 'sub')}],
            panes={'t5cz': {'get': {'address': 't5cz', 'state': 'live', 'status': {'state': 'idle'}}, 'read': '>\n'}},
        )

        summary = ac.run_auto_commit(
            worktrees=[clean_wt, lsof_wt, hc_wt, broken],
            state_dir=self.state_dir,
            active_path=self.active_path,
            dry_run=False,
            apply=True,
            nudge=True,
            now=self.now_ts,
            hc_bin=self.hc_bin,
            lsof_bin=self.lsof_bin,
        )
        by_name = {r['name']: r for r in summary['results']}
        self.assertEqual(by_name['wt-clean']['status'], 'clean')
        self.assertEqual(by_name['wt-lsof']['status'], 'skipped')
        self.assertIn('lsof', by_name['wt-lsof']['reason'])
        self.assertEqual(by_name['wt-hc']['status'], 'skipped')
        self.assertIn('herdr', by_name['wt-hc']['reason'])
        self.assertEqual(by_name['wt-broken']['status'], 'skipped')
        self.assertEqual(by_name['wt-broken']['reason'], 'broken-git')

        # No auto-save refs created
        self.assertEqual(_git(self.repo, 'for-each-ref', 'refs/heads/wip/auto-save/'), b'')

    def test_tier2_nudge_dedupe_and_draft_protection(self):
        wt = self._make_wt('wt-nudge', owner='t563')
        f = wt / 'work.txt'
        f.write_text('in progress\n', encoding='utf-8')
        self._age_file(f, 30)

        # 1. Draft in owner pane -> deferred, no send
        self._set_hc(
            terminals=[],
            panes={
                't5cz': {
                    'get': {'address': 't5cz', 'state': 'live', 'status': {'state': 'idle'}},
                    'read': '────\n> draft text\n────\n',
                }
            },
        )
        s1 = ac.run_auto_commit(
            worktrees=[wt],
            state_dir=self.state_dir,
            active_path=self.active_path,
            dry_run=False,
            apply=False,
            nudge=True,
            now=self.now_ts,
            hc_bin=self.hc_bin,
            lsof_bin=self.lsof_bin,
        )
        self.assertEqual(s1['results'][0]['status'], 'nudge-deferred')
        self.assertFalse(self.send_log.exists())

        # 2. Safe pane -> nudged once
        self._set_hc(
            terminals=[],
            panes={
                't5cz': {
                    'get': {'address': 't5cz', 'state': 'live', 'status': {'state': 'idle'}},
                    'read': '────\n>\n────\n',
                }
            },
        )
        s2 = ac.run_auto_commit(
            worktrees=[wt],
            state_dir=self.state_dir,
            active_path=self.active_path,
            dry_run=False,
            apply=False,
            nudge=True,
            now=self.now_ts,
            hc_bin=self.hc_bin,
            lsof_bin=self.lsof_bin,
        )
        self.assertEqual(s2['results'][0]['status'], 'nudged')
        sent = json.loads(self.send_log.read_text(encoding='utf-8'))
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]['address'], 't5cz')

        # 3. Re-run 2 hours later with identical changes -> deduped
        s3 = ac.run_auto_commit(
            worktrees=[wt],
            state_dir=self.state_dir,
            active_path=self.active_path,
            dry_run=False,
            apply=False,
            nudge=True,
            now=self.now_ts + 7200,
            hc_bin=self.hc_bin,
            lsof_bin=self.lsof_bin,
        )
        self.assertEqual(s3['results'][0]['status'], 'nudge-deduped')
        sent = json.loads(self.send_log.read_text(encoding='utf-8'))
        self.assertEqual(len(sent), 1)

    @requires_gitleaks
    def test_tier3_isolated_autosave_invariants_secrets_dedupe_and_prune(self):
        wt = self._make_wt('wt-autosave', owner='t563')
        (wt / 'safe.txt').write_text('important work\n', encoding='utf-8')
        (wt / 'staged.txt').write_text('staged content\n', encoding='utf-8')
        _git(wt, 'add', 'staged.txt')
        (wt / '.env').write_text('DB_PASS=secret\n', encoding='utf-8')
        (wt / 'leak.txt').write_text(
            'aws_access_key_id = ' + 'AKIA' + 'ABCDEFGHIJKLMNOP\n',
            encoding='utf-8',
        )
        for name in ('safe.txt', 'staged.txt', '.env', 'leak.txt'):
            self._age_file(wt / name, 80)

        live_index = Path(k.gout(wt, 'rev-parse', '--absolute-git-dir')) / 'index'
        before_head = _git(wt, 'rev-parse', 'HEAD')
        before_branch = _git(wt, 'symbolic-ref', '--short', 'HEAD')
        before_index_hash = hashlib.sha256(live_index.read_bytes()).hexdigest()
        before_status = _git(wt, 'status', '--porcelain=v1', '-z', '--untracked-files=all')
        before_files = {
            name: (wt / name).read_bytes()
            for name in ('base.txt', 'safe.txt', 'staged.txt', '.env', 'leak.txt')
        }

        summary = ac.run_auto_commit(
            worktrees=[wt],
            state_dir=self.state_dir,
            active_path=self.active_path,
            dry_run=False,
            apply=True,
            nudge=True,
            now=self.now_ts,
            hc_bin=self.hc_bin,
            lsof_bin=self.lsof_bin,
        )
        res = summary['results'][0]
        self.assertEqual(res['tier'], 3)
        self.assertEqual(res['status'], 'committed')
        ref = res['ref']
        self.assertTrue(ref.startswith('refs/heads/wip/auto-save/demo-repo__wt-autosave-20261130'))

        # Verify ALL non-destructive invariants
        self.assertEqual(_git(wt, 'rev-parse', 'HEAD'), before_head)
        self.assertEqual(_git(wt, 'symbolic-ref', '--short', 'HEAD'), before_branch)
        self.assertEqual(hashlib.sha256(live_index.read_bytes()).hexdigest(), before_index_hash)
        self.assertEqual(_git(wt, 'status', '--porcelain=v1', '-z', '--untracked-files=all'), before_status)
        for name, expected_bytes in before_files.items():
            self.assertEqual((wt / name).read_bytes(), expected_bytes)

        # Verify commit contents: safe files included, secrets excluded
        tree_names = _git(wt, 'ls-tree', '-r', '--name-only', ref).decode().splitlines()
        self.assertIn('base.txt', tree_names)
        self.assertIn('safe.txt', tree_names)
        self.assertIn('staged.txt', tree_names)
        self.assertNotIn('.env', tree_names)
        self.assertNotIn('leak.txt', tree_names)
        self.assertEqual(_git(wt, 'show', f'{ref}:safe.txt'), b'important work\n')
        self.assertEqual(_git(wt, 'show', f'{ref}:staged.txt'), b'staged content\n')

        # Verify commit metadata
        meta = _git(wt, 'log', '-1', '--format=%an|%ae|%cn|%ce|%s', ref).decode().strip()
        self.assertTrue(meta.startswith('worktree-keeper|worktree-keeper@local|worktree-keeper|worktree-keeper@local|wip(auto-save):'))

        # Verify summary JSON written
        self.assertTrue((self.state_dir / 'auto-commit-latest.json').is_file())

        # Re-run with identical tree -> status: 'unchanged', no duplicate commit
        first_commit = res['commit']
        s_repeat = ac.run_auto_commit(
            worktrees=[wt],
            state_dir=self.state_dir,
            active_path=self.active_path,
            dry_run=False,
            apply=True,
            nudge=True,
            now=self.now_ts + 3600,
            hc_bin=self.hc_bin,
            lsof_bin=self.lsof_bin,
        )
        self.assertEqual(s_repeat['results'][0]['status'], 'unchanged')
        self.assertEqual(_git(wt, 'rev-parse', ref).decode().strip(), first_commit)

        # Verify pruning keeps latest 7 auto-save refs and preserves non-autosave branches
        slug = ac.sanitize_slug('demo-repo', 'wt-autosave')
        for day in range(10, 19):  # 9 older refs
            _git(wt, 'update-ref', f'refs/heads/wip/auto-save/{slug}-202611{day:02d}', first_commit)
        (wt / 'safe.txt').write_text('second version\n', encoding='utf-8')
        self._age_file(wt / 'safe.txt', 80)
        s_prune = ac.run_auto_commit(
            worktrees=[wt],
            state_dir=self.state_dir,
            active_path=self.active_path,
            dry_run=False,
            apply=True,
            nudge=False,
            now=self.now_ts + 86400,
            hc_bin=self.hc_bin,
            lsof_bin=self.lsof_bin,
        )
        self.assertEqual(s_prune['results'][0]['status'], 'committed')
        remaining = _git(wt, 'for-each-ref', '--format=%(refname)', f'refs/heads/wip/auto-save/{slug}-*').decode().splitlines()
        self.assertEqual(len(remaining), 7)
        # Working branch and main remain completely untouched
        self.assertEqual(_git(wt, 'rev-parse', 'HEAD'), before_head)
        self.assertEqual(
            subprocess.run(['git', '-C', str(wt), 'show-ref', '--verify', '--quiet', 'refs/heads/main']).returncode,
            0,
        )

    def test_missing_gitleaks_fails_closed_with_zero_ref_creation(self):
        wt = self._make_wt('wt-noscanner', owner=None)
        (wt / 'work.txt').write_text('needs autosave\n', encoding='utf-8')
        self._age_file(wt / 'work.txt', 30)  # owner unresolvable + >= 24h -> Tier 3

        with mock.patch.object(k, 'gitleaks_executable', side_effect=RuntimeError('secret scan unavailable: gitleaks missing')):
            summary = ac.run_auto_commit(
                worktrees=[wt],
                state_dir=self.state_dir,
                active_path=self.active_path,
                dry_run=False,
                apply=True,
                nudge=False,
                now=self.now_ts,
                hc_bin=self.hc_bin,
                lsof_bin=self.lsof_bin,
            )
        res = summary['results'][0]
        self.assertEqual(res['tier'], 3)
        self.assertEqual(res['status'], 'scan-unavailable')
        self.assertEqual(_git(self.repo, 'for-each-ref', 'refs/heads/wip/auto-save/'), b'')

    def test_fail_closed_guards_symlink_shared_meta_hc_and_lsof_errors(self):
        wt1 = self._make_wt('wt-shared-orig')
        (wt1 / 'a.txt').write_text('dirty\n', encoding='utf-8')
        self._age_file(wt1 / 'a.txt', 80)

        wt_dup = self.root / 'demo-repo' / 'wt-shared-dup'
        wt_dup.mkdir()
        (wt_dup / '.git').write_text((wt1 / '.git').read_text(encoding='utf-8'), encoding='utf-8')

        wt_sym = self.root / 'demo-repo' / 'wt-symlink'
        wt_sym.symlink_to(wt1, target_is_directory=True)

        wt_err = self._make_wt('wt-guard-err')
        (wt_err / 'b.txt').write_text('dirty\n', encoding='utf-8')
        self._age_file(wt_err / 'b.txt', 80)

        # 1. lsof error (exit 2) fails closed
        self._set_lsof({'default': 'error'})
        s_lsof_err = ac.run_auto_commit(
            worktrees=[wt1, wt_dup, wt_sym, wt_err],
            state_dir=self.state_dir,
            active_path=self.active_path,
            dry_run=False,
            apply=True,
            nudge=False,
            now=self.now_ts,
            hc_bin=self.hc_bin,
            lsof_bin=self.lsof_bin,
        )
        by_name = {r['name']: r for r in s_lsof_err['results']}
        self.assertEqual(by_name['wt-shared-orig']['reason'], 'shared-metadata')
        self.assertEqual(by_name['wt-shared-dup']['reason'], 'shared-metadata')
        self.assertEqual(by_name['wt-symlink']['reason'], 'symlink')
        self.assertEqual(by_name['wt-guard-err']['status'], 'skipped')
        self.assertIn('lsof failed', by_name['wt-guard-err']['reason'])

        # 2. hc ls failure when apply=True fails closed
        self._set_lsof({'default': 'empty'})
        self._set_hc(ls_fail=True)
        s_hc_err = ac.run_auto_commit(
            worktrees=[wt_err],
            state_dir=self.state_dir,
            active_path=self.active_path,
            dry_run=False,
            apply=True,
            nudge=False,
            now=self.now_ts,
            hc_bin=self.hc_bin,
            lsof_bin=self.lsof_bin,
        )
        self.assertEqual(s_hc_err['results'][0]['status'], 'skipped')
        self.assertIn('hc ls failed', s_hc_err['results'][0]['reason'])
        self.assertEqual(_git(self.repo, 'for-each-ref', 'refs/heads/wip/auto-save/'), b'')

    @requires_gitleaks
    def test_checked_out_autosave_ref_never_mutated_or_pruned(self):
        wt = self._make_wt('wt-protected', owner='t563')
        (wt / 'work.txt').write_text('version 1\n', encoding='utf-8')
        self._age_file(wt / 'work.txt', 80)

        slug = ac.sanitize_slug('demo-repo', 'wt-protected')
        today_ref = f'refs/heads/wip/auto-save/{slug}-20261130'
        base_sha = _git(self.repo, 'rev-parse', 'HEAD').decode().strip()

        # (a) Check out today's autosave ref in another worktree -> MUST NOT advance it
        _git(self.repo, 'update-ref', today_ref, base_sha)
        checked_out_wt = self.base / 'wt-checked-out-today'
        _git(self.repo, 'worktree', 'add', '-q', str(checked_out_wt), f'wip/auto-save/{slug}-20261130')

        s1 = ac.run_auto_commit(
            worktrees=[wt],
            state_dir=self.state_dir,
            active_path=self.active_path,
            dry_run=False,
            apply=True,
            nudge=False,
            now=self.now_ts,
            hc_bin=self.hc_bin,
            lsof_bin=self.lsof_bin,
        )
        self.assertEqual(s1['results'][0]['status'], 'skipped-checked-out-autosave-ref')
        self.assertEqual(_git(self.repo, 'rev-parse', today_ref).decode().strip(), base_sha)

        # (b) Check out an old autosave ref scheduled for pruning -> MUST NOT delete it
        old_checked_out_ref = f'refs/heads/wip/auto-save/{slug}-20261110'
        for day in range(10, 19):  # 9 older refs
            _git(self.repo, 'update-ref', f'refs/heads/wip/auto-save/{slug}-202611{day:02d}', base_sha)
        checked_out_old_wt = self.base / 'wt-checked-out-old'
        _git(self.repo, 'worktree', 'add', '-q', str(checked_out_old_wt), f'wip/auto-save/{slug}-20261110')

        # Run autosave for next day (20261201, NOT checked out) -> triggers prune of older refs
        s2 = ac.run_auto_commit(
            worktrees=[wt],
            state_dir=self.state_dir,
            active_path=self.active_path,
            dry_run=False,
            apply=True,
            nudge=False,
            now=self.now_ts + 86400,
            hc_bin=self.hc_bin,
            lsof_bin=self.lsof_bin,
        )
        res2 = s2['results'][0]
        self.assertEqual(res2['status'], 'committed')
        # Checked-out old ref MUST survive pruning
        rc_old = subprocess.run(
            ['git', '-C', str(self.repo), 'show-ref', '--verify', '--quiet', old_checked_out_ref]
        ).returncode
        self.assertEqual(rc_old, 0)
        self.assertNotIn(old_checked_out_ref, res2['pruned'])
        # Unchecked-out expired ref (20261111) WAS pruned
        self.assertIn(f'refs/heads/wip/auto-save/{slug}-20261111', res2['pruned'])

    def test_is_terminal_dead_fails_safe_on_transient_hc_get_error(self):
        self._set_hc(
            terminals=[],
            panes={
                't_flaky': {'get_fail': True},
                't_live': {'get': {'address': 't_live', 'state': 'live', 'status': {'state': 'idle'}}},
                't_exited': {'get': {'address': 't_exited', 'state': 'exited', 'status': {'state': 'done'}}},
            },
        )
        # Transient exit 1 -> NOT dead (fail-safe)
        self.assertFalse(ac._is_terminal_dead('t_flaky', hc_bin=self.hc_bin))
        # Confirmed live -> NOT dead
        self.assertFalse(ac._is_terminal_dead('t_live', hc_bin=self.hc_bin))
        # Confirmed exited -> dead
        self.assertTrue(ac._is_terminal_dead('t_exited', hc_bin=self.hc_bin))
        # Confirmed not_found -> dead
        self.assertTrue(ac._is_terminal_dead('t_nonexistent', hc_bin=self.hc_bin))

        # Integration check: 30h idle worktree whose owner has transient hc get error stays Tier 2 (NOT Tier 3!)
        self._set_hc(terminals=[], panes={'t5cz': {'get_fail': True}})
        wt = self._make_wt('wt-flaky-owner', owner='t563')
        (wt / 'draft.txt').write_text('wip\n', encoding='utf-8')
        self._age_file(wt / 'draft.txt', 30)
        summary = ac.run_auto_commit(
            worktrees=[wt],
            state_dir=self.state_dir,
            active_path=self.active_path,
            dry_run=True,
            apply=False,
            nudge=False,
            now=self.now_ts,
            hc_bin=self.hc_bin,
            lsof_bin=self.lsof_bin,
        )
        self.assertEqual(summary['results'][0]['tier'], 2)
        self.assertEqual(summary['results'][0]['status'], 'eligible-nudge')

    @requires_gitleaks
    def test_sanitize_slug_korean_collision_free_and_unborn_head_empty_tree(self):
        s_a = ac.sanitize_slug('demo-repo', '기능-가나다')
        s_b = ac.sanitize_slug('demo-repo', '기능-라마바')
        self.assertNotEqual(s_a, s_b)
        self.assertEqual(ac.sanitize_slug('demo-repo', 'wt-autosave'), 'demo-repo__wt-autosave')
        for slug in (s_a, s_b, ac.sanitize_slug('---', '...')):
            self.assertEqual(
                subprocess.run(
                    ['git', '-C', str(self.repo), 'check-ref-format', f'refs/heads/wip/auto-save/{slug}-20261130']
                ).returncode,
                0,
                slug,
            )

        # Unborn HEAD with only a secret file (empty resulting tree) -> no-eligible-changes, zero refs
        unborn = self.base / 'unborn-repo'
        unborn.mkdir()
        _git(unborn, 'init', '-q', '-b', 'main')
        _git(unborn, 'config', 'user.name', 'Test')
        _git(unborn, 'config', 'user.email', 'test@example.invalid')
        (unborn / '.env').write_text('SECRET=123\n', encoding='utf-8')
        res = ac.create_isolated_autosave_commit(unborn, now_ts=self.now_ts)
        self.assertEqual(res['status'], 'no-eligible-changes')
        self.assertEqual(_git(unborn, 'for-each-ref', 'refs/heads/wip/auto-save/'), b'')


if __name__ == '__main__':
    unittest.main()
