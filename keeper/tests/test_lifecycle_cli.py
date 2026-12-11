from __future__ import annotations

import datetime as dt
import gzip
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
KEEPER_DIR = REPO_ROOT / 'keeper'
KEEPER_SCRIPT = KEEPER_DIR / 'keeper.py'

if str(KEEPER_DIR) not in sys.path:
    sys.path.insert(0, str(KEEPER_DIR))

import push_monitor as pm
from gitleaks_support import requires_gitleaks

k = pm.k
ac = k._sibling('auto_commit')
ml = k._sibling('mybook_lifecycle')
roles = k._sibling('roles')


def _cmd(*args, cwd=None, env=None):
    merged = os.environ.copy()
    merged.update(
        GIT_CONFIG_NOSYSTEM='1',
        GIT_CONFIG_GLOBAL='/dev/null',
        GIT_OPTIONAL_LOCKS='0',
    )
    if env:
        merged.update(env)
    proc = subprocess.run(
        [str(a) for a in args],
        cwd=str(cwd) if cwd is not None else None,
        env=merged,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if proc.returncode != 0:
        raise AssertionError(
            f'cmd {args!r} failed ({proc.returncode}): {proc.stderr.decode("utf-8", "replace")}'
        )
    return proc.stdout


def _git(repo: Path, *args: str, env=None) -> bytes:
    return _cmd('git', '-C', str(repo), *args, env=env)


def _init_repo_with_origin(base: Path, name: str = 'sample') -> tuple[Path, Path]:
    origin = base / f'{name}-origin.git'
    repo = base / name
    origin.mkdir(parents=True, exist_ok=True)
    repo.mkdir(parents=True, exist_ok=True)
    _cmd('git', 'init', '-q', '--bare', str(origin))
    _git(repo, 'init', '-q', '-b', 'main')
    _git(repo, 'config', 'user.name', 'Test User')
    _git(repo, 'config', 'user.email', 'test@example.invalid')
    (repo / 'README.md').write_text('hello\n', encoding='utf-8')
    _git(repo, 'add', 'README.md')
    _git(repo, 'commit', '-qm', 'initial')
    _git(repo, 'remote', 'add', 'origin', str(origin))
    _git(repo, 'push', '-q', '-u', 'origin', 'main')
    return repo, origin


def _run_keeper_subprocess(args: list[str], fake_home: Path) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env.update(
        HOME=str(fake_home),
        GIT_CONFIG_NOSYSTEM='1',
        GIT_CONFIG_GLOBAL='/dev/null',
        GIT_OPTIONAL_LOCKS='0',
    )
    return subprocess.run(
        [sys.executable, str(KEEPER_SCRIPT), *args],
        cwd=str(REPO_ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


class LifecycleCliIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='keeper-lifecycle-cli-')
        self.base = Path(self.tmp.name)
        self.fake_home = self.base / 'home'
        self.fake_home.mkdir()
        self.state_dir = self.base / 'state'
        self.state_dir.mkdir()
        self.root = self.base / 'workspaces'
        self.root.mkdir()
        self.mount = self.base / 'fake-mybook'
        self.active_json = self.base / 'active.json'
        self.active_json.write_text(
            json.dumps(
                {
                    't55k': {'address': 't9aa', 'role': '전체 총괄'},
                    't561': {'address': 't9bb', 'role': '콘텐츠 스튜디오 총괄'},
                    't565': {'address': 't9cc', 'role': '학익 프로젝트 총괄'},
                    't563': {'address': 't9dd', 'role': '깃밥 프로젝트 총괄'},
                },
                ensure_ascii=False,
            ),
            encoding='utf-8',
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_package_and_script_imports_clean(self):
        proc = subprocess.run(
            [
                sys.executable,
                '-c',
                (
                    'from keeper import keeper, roles, push_monitor, auto_commit, mybook_lifecycle; '
                    'assert hasattr(keeper, "main"); '
                    'assert hasattr(push_monitor, "run_push_check"); '
                    'assert hasattr(auto_commit, "run_auto_commit"); '
                    'assert hasattr(mybook_lifecycle, "run_mirror"); '
                    'assert hasattr(roles, "resolve_owner"); '
                    'print("PKG_IMPORT_OK")'
                ),
            ],
            cwd=str(REPO_ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn('PKG_IMPORT_OK', proc.stdout)

    def test_subprocess_cli_all_four_subcommands_dry_run(self):
        repo, _ = _init_repo_with_origin(self.base, 'app')
        # Add 1 unpushed commit
        (repo / 'feature.txt').write_text('unpushed\n', encoding='utf-8')
        _git(repo, 'add', 'feature.txt')
        _git(repo, 'commit', '-qm', 'unpushed commit')

        # Create a worktree for auto-commit
        wt = self.root / 'app' / 'idle-wt'
        wt.parent.mkdir(parents=True, exist_ok=True)
        _git(repo, 'worktree', 'add', '-qb', 'keeper/idle-wt', str(wt), 'main')
        (wt / 'draft.txt').write_text('wip\n', encoding='utf-8')
        old_ts = time.time() - 80 * 3600
        os.utime(wt / 'draft.txt', (old_ts, old_ts))

        # Populate fake HOME cold-data source for offload (never touches real HOME)
        cold_dir = self.fake_home / '.codex' / 'sessions' / 'old-session'
        cold_dir.mkdir(parents=True)
        cold_file = cold_dir / 'log.jsonl'
        cold_file.write_text('{"event":"old"}\n', encoding='utf-8')
        old_cold = time.time() - 30 * 86400
        os.utime(cold_file, (old_cold, old_cold))
        os.utime(cold_dir, (old_cold, old_cold))

        # 1. push-check --dry-run
        p1 = _run_keeper_subprocess(
            [
                'push-check',
                '--dry-run',
                '--root', str(self.root),
                '--state-dir', str(self.state_dir),
                '--active-json', str(self.active_json),
                str(repo),
            ],
            self.fake_home,
        )
        self.assertEqual(p1.returncode, 0, p1.stderr)
        d1 = json.loads(p1.stdout)
        self.assertTrue(d1['dry_run'])
        self.assertEqual(d1['notify_status'], 'none')
        self.assertEqual(len(d1['repos']), 1)
        self.assertEqual(d1['repos'][0]['ahead'], 1)
        self.assertFalse((self.state_dir / 'push-check-latest.json').exists())

        # 2. mirror --dry-run
        p2 = _run_keeper_subprocess(
            [
                'mirror',
                '--dry-run',
                '--root', str(self.root),
                '--state-dir', str(self.state_dir),
                '--mount', str(self.mount),
                str(repo),
            ],
            self.fake_home,
        )
        self.assertEqual(p2.returncode, 0, p2.stderr)
        d2 = json.loads(p2.stdout)
        self.assertTrue(d2['ok'])
        self.assertTrue(d2['dry_run'])
        self.assertEqual(d2['total_repos'], 1)
        self.assertEqual(d2['repos'][0]['action'], 'planned')
        self.assertFalse(self.mount.exists())

        # 3. offload --dry-run --hf-link-plan
        p3 = _run_keeper_subprocess(
            [
                'offload',
                '--dry-run',
                '--state-dir', str(self.state_dir),
                '--mount', str(self.mount),
                '--days', '14',
                '--hf-link-plan',
            ],
            self.fake_home,
        )
        self.assertEqual(p3.returncode, 0, p3.stderr)
        d3 = json.loads(p3.stdout)
        self.assertTrue(d3['ok'])
        self.assertTrue(d3['dry_run'])
        self.assertFalse(d3['apply'])
        self.assertIn('hf_link_plan', d3)
        self.assertEqual(d3['categories']['codex-sessions']['candidate_count'], 1)
        self.assertTrue(cold_file.exists())
        self.assertFalse(self.mount.exists())

        # 4. auto-commit --dry-run
        p4 = _run_keeper_subprocess(
            [
                'auto-commit',
                '--dry-run',
                '--root', str(self.root),
                '--state-dir', str(self.state_dir),
                '--active-json', str(self.active_json),
                '--nudge-hours', '24',
                '--autosave-hours', '72',
            ],
            self.fake_home,
        )
        self.assertEqual(p4.returncode, 0, p4.stderr)
        d4 = json.loads(p4.stdout)
        self.assertTrue(d4['dry_run'])
        self.assertFalse(d4['apply'])
        self.assertFalse(d4['nudge'])
        self.assertEqual(len(d4['results']), 1)
        self.assertEqual(d4['results'][0]['status'], 'eligible-autosave')
        self.assertFalse((self.state_dir / 'auto-commit-latest.json').exists())
        self.assertEqual(_git(wt, 'for-each-ref', '--format=%(refname)', 'refs/heads/wip/auto-save/'), b'')

    def test_inprocess_main_and_dry_run_overrides_apply_and_notify(self):
        repo, _ = _init_repo_with_origin(self.base, 'override')
        policy_file = self.base / 'push-policy.json'
        policy_file.write_text(
            json.dumps({'commit_threshold': 1, 'age_days': 3, 'core_repos': []}),
            encoding='utf-8',
        )
        (repo / 'change.txt').write_text('ok\n', encoding='utf-8')
        _git(repo, 'add', 'change.txt')
        _git(repo, 'commit', '-qm', 'one unpushed commit')

        wt = self.root / 'override' / 'wt1'
        wt.parent.mkdir(parents=True, exist_ok=True)
        _git(repo, 'worktree', 'add', '-qb', 'keeper/wt1', str(wt), 'main')
        (wt / 'wip.txt').write_text('hello\n', encoding='utf-8')
        old_ts = time.time() - 80 * 3600
        os.utime(wt / 'wip.txt', (old_ts, old_ts))

        # push-check: --dry-run overrides --notify (no hc send, no state write)
        out = io.StringIO()
        with mock.patch.object(roles, '_run_cmd', side_effect=AssertionError('hc must not run in dry-run')), \
                mock.patch('sys.stdout', out):
            rc = k.main([
                'push-check',
                '--notify',
                '--dry-run',
                '--state-dir', str(self.state_dir),
                '--policy', str(policy_file),
                '--active-json', str(self.active_json),
                str(repo),
            ])
        self.assertEqual(rc, 0)
        res_push = json.loads(out.getvalue())
        self.assertTrue(res_push['dry_run'])
        self.assertTrue(res_push['notify'])
        self.assertEqual(res_push['notify_status'], 'dry-run')
        self.assertEqual(len(res_push['alerts']), 1)
        self.assertFalse((self.state_dir / 'push-alert-state.json').exists())
        self.assertFalse((self.state_dir / 'push-check-latest.json').exists())

        # push-check default (neither --notify nor --dry-run) is read-only
        out = io.StringIO()
        with mock.patch.object(roles, '_run_cmd', side_effect=AssertionError('hc must not run by default')), \
                mock.patch('sys.stdout', out):
            rc = k.main([
                'push-check',
                '--state-dir', str(self.state_dir),
                '--policy', str(policy_file),
                '--active-json', str(self.active_json),
                str(repo),
            ])
        self.assertEqual(rc, 0)
        res_push_default = json.loads(out.getvalue())
        self.assertTrue(res_push_default['dry_run'])
        self.assertFalse(res_push_default['notify'])
        self.assertEqual(res_push_default['notify_status'], 'none')
        self.assertFalse((self.state_dir / 'push-check-latest.json').exists())

        # mirror: --dry-run overrides --apply (and default without --apply is dry-run)
        for extra_flags in ([], ['--apply', '--dry-run']):
            out = io.StringIO()
            with mock.patch('sys.stdout', out):
                rc = k.main([
                    'mirror',
                    *extra_flags,
                    '--state-dir', str(self.state_dir),
                    '--mount', str(self.mount),
                    str(repo),
                ])
            self.assertEqual(rc, 0)
            res_mirror = json.loads(out.getvalue())
            self.assertTrue(res_mirror['ok'])
            self.assertTrue(res_mirror['dry_run'])
            self.assertEqual(res_mirror['repos'][0]['action'], 'planned')
            self.assertFalse(self.mount.exists())

        # offload: --dry-run overrides --apply (isolated sources)
        cold_root = self.base / 'isolated-cold'
        old_item = cold_root / 'item1'
        old_item.mkdir(parents=True)
        (old_item / 'data.txt').write_text('keep me\n', encoding='utf-8')
        old_mtime = time.time() - 30 * 86400
        os.utime(old_item / 'data.txt', (old_mtime, old_mtime))
        os.utime(old_item, (old_mtime, old_mtime))

        with mock.patch.object(ml, 'DEFAULT_OFFLOAD_SOURCES', {'codex-sessions': cold_root}), \
                mock.patch.object(ml, 'HF_CACHE_DIR', self.base / 'no-hf'):
            for extra_flags in ([], ['--apply', '--dry-run']):
                out = io.StringIO()
                with mock.patch('sys.stdout', out):
                    rc = k.main([
                        'offload',
                        *extra_flags,
                        '--state-dir', str(self.state_dir),
                        '--mount', str(self.mount),
                        '--days', '14',
                    ])
                self.assertEqual(rc, 0)
                res_offload = json.loads(out.getvalue())
                self.assertTrue(res_offload['ok'])
                self.assertTrue(res_offload['dry_run'])
                self.assertFalse(res_offload['apply'])
                self.assertEqual(res_offload['total_offloaded'], 0)
                self.assertTrue((old_item / 'data.txt').exists())
                self.assertFalse(self.mount.exists())

        # auto-commit: --dry-run overrides --apply and --nudge
        out = io.StringIO()
        with mock.patch.object(ac, '_load_live_herdr_cwds', return_value=(True, [], 'ok')), \
                mock.patch.object(ac, '_check_lsof_empty', return_value=(True, 'ok')), \
                mock.patch.object(roles, '_run_cmd', side_effect=AssertionError('hc send must not run in dry-run')), \
                mock.patch('sys.stdout', out):
            rc = k.main([
                'auto-commit',
                '--apply',
                '--nudge',
                '--dry-run',
                '--root', str(self.root),
                '--state-dir', str(self.state_dir),
                '--active-json', str(self.active_json),
            ])
        self.assertEqual(rc, 0)
        res_ac = json.loads(out.getvalue())
        self.assertTrue(res_ac['dry_run'])
        self.assertFalse(res_ac['apply'])
        self.assertFalse(res_ac['nudge'])
        self.assertEqual(res_ac['results'][0]['status'], 'eligible-autosave')
        self.assertEqual(_git(wt, 'for-each-ref', '--format=%(refname)', 'refs/heads/wip/auto-save/'), b'')
        self.assertFalse((self.state_dir / 'auto-commit-latest.json').exists())

    def test_classify_origin_main_tracking_avoids_false_behind_flag(self):
        repo, _ = _init_repo_with_origin(self.base, 'track')

        # Create worktree tracking origin/main
        wt_origin = self.root / 'track' / 'tracks-origin'
        wt_origin.parent.mkdir(parents=True, exist_ok=True)
        _git(repo, 'worktree', 'add', '-qb', 'keeper/tracks-origin', str(wt_origin), 'origin/main')
        _git(wt_origin, 'branch', '--set-upstream-to=origin/main', 'keeper/tracks-origin')

        # Create sibling worktree WITHOUT origin/main tracking (uses local main)
        wt_local = self.root / 'track' / 'tracks-local'
        _git(repo, 'worktree', 'add', '-qb', 'keeper/tracks-local', str(wt_local), 'main')

        # Advance local main by 25 commits without pushing to origin
        for i in range(25):
            (repo / 'README.md').write_text(f'local main commit {i}\n', encoding='utf-8')
            _git(repo, 'commit', '-qam', f'local commit {i}')

        ctx = {
            'users': [],
            'plists': [],
            'complete': True,
            'moved_primary_paths': {str(repo.resolve())},
        }
        item_origin = k.classify(wt_origin, set(), ctx)
        self.assertEqual(item_origin['behind'], 0)
        self.assertEqual(item_origin['behind_ref'], 'origin/main')
        self.assertFalse(any('behind' in flag for flag in item_origin['flags']), item_origin['flags'])

        item_local = k.classify(wt_local, set(), ctx)
        self.assertEqual(item_local['behind'], 25)
        self.assertEqual(item_local['behind_ref'], 'main')
        self.assertIn('behind main 25 commits', item_local['flags'])

    @requires_gitleaks
    def test_snapshot_cli_rotates_oversized_snapshot_log(self):
        repo, _ = _init_repo_with_origin(self.base, 'snaplog')
        (repo / 'note.txt').write_text('changed\n', encoding='utf-8')

        log_path = self.state_dir / 'snapshot.log'
        # Write >20 MiB repetitive payload (compresses very fast, tests real default threshold)
        chunk = b'keeper snapshot log line 0123456789abcdef\n' * 1024
        repeats = (k.SNAPSHOT_LOG_MAX_BYTES // len(chunk)) + 2
        with log_path.open('wb') as f:
            for _ in range(repeats):
                f.write(chunk)
        original_size = log_path.stat().st_size
        original_inode = log_path.stat().st_ino
        self.assertGreater(original_size, k.SNAPSHOT_LOG_MAX_BYTES)

        # Dry-run must NOT rotate snapshot.log
        out = io.StringIO()
        with mock.patch('sys.stdout', out):
            rc_dry = k.main([
                'snapshot',
                '--dry-run',
                '--root', str(self.root),
                '--state-dir', str(self.state_dir),
                str(repo),
            ])
        self.assertEqual(rc_dry, 0)
        self.assertEqual(log_path.stat().st_size, original_size)
        self.assertEqual(list(self.state_dir.glob('snapshot.log.*.gz')), [])

        # Real snapshot rotates snapshot.log cleanly while preserving inode
        out = io.StringIO()
        with mock.patch('sys.stdout', out):
            rc = k.main([
                'snapshot',
                '--root', str(self.root),
                '--state-dir', str(self.state_dir),
                str(repo),
            ])
        self.assertEqual(rc, 0)
        self.assertEqual(log_path.stat().st_size, 0)
        self.assertEqual(log_path.stat().st_ino, original_inode)
        archives = list(self.state_dir.glob('snapshot.log.*.gz'))
        self.assertEqual(len(archives), 1)
        with gzip.open(archives[0], 'rb') as gz:
            decompressed_len = sum(len(part) for part in iter(lambda: gz.read(1024 * 1024), b''))
        self.assertEqual(decompressed_len, original_size)

    def test_write_report_dynamic_role_resolution_and_backward_compat(self):
        repo, _ = _init_repo_with_origin(self.base, 'board')
        wt_legacy = self.root / 'board' / 'legacy-owner'
        wt_role = self.root / 'board' / 'role-owner'
        wt_unowned = self.root / 'board' / 'unowned'
        wt_legacy.parent.mkdir(parents=True, exist_ok=True)
        _git(repo, 'worktree', 'add', '-qb', 'keeper/legacy', str(wt_legacy), 'main')
        _git(repo, 'worktree', 'add', '-qb', 'keeper/role', str(wt_role), 'main')
        _git(repo, 'worktree', 'add', '-qb', 'keeper/unowned', str(wt_unowned), 'main')
        for wt in (wt_legacy, wt_role, wt_unowned):
            (wt / 'dirty.txt').write_text('x\n', encoding='utf-8')
        k.atomic_json(k.metadata(wt_legacy) / 'keeper.json', {'owner': 't2pq'})
        k.atomic_json(k.metadata(wt_role) / 'keeper.json', {'owner': 'gitbap-lead'})

        ctx = {'users': [], 'plists': [], 'complete': True}
        with mock.patch.object(k, 'moved_roots', return_value=[repo]):
            report = k.check(self.root, ctx, main_paths=[])
        report['free_bytes'] = 100 * k.GB

        board_dyn = self.base / 'board-dynamic.md'
        with mock.patch.object(k, 'run', side_effect=AssertionError('write_report must not launch processes')):
            k.write_report(report, self.base / 'state-dyn', board_dyn, active_path=self.active_json)
        dyn_text = board_dyn.read_text(encoding='utf-8')
        self.assertIn('### 전체 총괄 (t9aa)', dyn_text)
        self.assertIn('### 학익 프로젝트 총괄 (t9cc)', dyn_text)
        self.assertIn('### 깃밥 프로젝트 총괄 (t9dd)', dyn_text)

        # Default (active_path=None) retains legacy OWNER_LABELS compatibility for t2py / t2pq
        board_compat = self.base / 'board-compat.md'
        with mock.patch.object(k, 'run', side_effect=AssertionError('write_report must not launch processes')):
            k.write_report(report, self.base / 'state-compat', board_compat)
        compat_text = board_compat.read_text(encoding='utf-8')
        self.assertIn('### 스튜디오 총괄 (t2py)', compat_text)
        self.assertIn('### 학익 총괄 (t2pq)', compat_text)

    def test_auto_commit_cli_returns_nonzero_on_scan_unavailable_or_error(self):
        for bad_status in ('scan-unavailable', 'error'):
            out = io.StringIO()
            fake_result = {
                'timestamp': '2026-11-30T00:00:00+00:00',
                'dry_run': False,
                'apply': True,
                'nudge': False,
                'counts': {bad_status: 1},
                'results': [{'path': '/tmp/wt', 'name': 'wt', 'tier': 3, 'status': bad_status}],
            }
            with mock.patch.object(ac, 'run_auto_commit', return_value=fake_result), \
                    mock.patch('sys.stdout', out):
                rc = k.main([
                    'auto-commit',
                    '--apply',
                    '--root', str(self.root),
                    '--state-dir', str(self.state_dir),
                ])
            self.assertEqual(rc, 1, f'expected rc=1 for status={bad_status}')


if __name__ == '__main__':
    unittest.main()
