"""Run capacity integration tests: temporary repositories and in-process Orca doubles."""
import argparse
from contextlib import redirect_stdout
from io import StringIO
import json
import multiprocessing
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import awo_audit
import awo_capacity as cap
import awo_request
import awo_start
import awo_lifecycle
from awo_state import project_lock


def hold_lock(repo, ready, release):
    with project_lock(repo):
        ready.set()
        release.wait(10)


class CapacityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.repo = self.root / 'repo'
        self.conf = self.root / 'projects.yaml'
        env = {'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_NOSYSTEM': '1',
               'GIT_AUTHOR_NAME': 'Test', 'GIT_COMMITTER_NAME': 'Test',
               'GIT_AUTHOR_EMAIL': 'test@example.invalid', 'GIT_COMMITTER_EMAIL': 'test@example.invalid',
               'AWO_PROJECTS_FILE': str(self.conf), 'ORCA_TERMINAL_HANDLE': 'term_owner'}
        self.env = patch.dict(os.environ, env)
        self.env.start()
        self.addCleanup(self.env.stop)
        subprocess.run(['git', 'init', '-b', 'main', str(self.repo)], check=True, capture_output=True)
        subprocess.run(['git', '-C', str(self.repo), 'commit', '--allow-empty', '-m', 'base'], check=True, capture_output=True)
        self.conf.write_text(f'projects:\n  sample:\n    path: "{self.repo}"\n    base_ref: main\n    max_worktrees: 1\n')
        self.caller = {'run': 'run_owner', 'coordinator': 'term_owner', 'runtime': 'runtime_a',
                       'host': 'host_a', 'host_id': 'node_a'}
        self.identity = patch.object(cap, 'owner', return_value=self.caller)
        self.identity.start()
        self.addCleanup(self.identity.stop)
        self.original_run = subprocess.run

    def command(self, *args):
        with patch.object(sys, 'argv', ['awo_capacity.py', *args]), redirect_stdout(StringIO()):
            return cap.main()

    def grant(self, extra=2):
        self.command('grant', 'sample', '--extra', str(extra), '--hours', '1', '--goal', 'parallel work',
                     '--reason', 'independent work', '--checkpoint', 'after review')

    def git(self, *args):
        return subprocess.run(['git', '-C', str(self.repo), *args], check=True, capture_output=True, text=True).stdout.strip()

    def launch(self, task, fail=False):
        args = argparse.Namespace(project='sample', task=task, agent='none', goal=task, worktree=None, new_session=False)
        def fake_run(argv, *args, **kwargs):
            if argv[0].endswith('orca-repo-id.sh'):
                return subprocess.CompletedProcess(argv, 0, stdout='test-repo\n', stderr='')
            return self.original_run(argv, *args, **kwargs)
        def fake_orca(*argv):
            if fail:
                raise RuntimeError('ambiguous outcome')
            name = argv[argv.index('--name') + 1]
            path = self.root / name
            self.git('worktree', 'add', '-b', 'codex/' + name, str(path), 'main')
            return {'ok': True, 'result': {'path': str(path)}}
        with patch.object(awo_start.subprocess, 'run', side_effect=fake_run), patch.object(awo_start, 'orca', side_effect=fake_orca):
            return awo_start.dispatch(args)

    def test_owner_creation_counts_primary_and_other_run_cannot_use_extra(self):
        original = self.conf.read_bytes()
        self.grant(1)
        self.assertEqual(cap.active_limit('sample', self.repo, 1, 1), 2)
        with patch.object(cap, 'owner', return_value={**self.caller, 'run': 'run_other'}):
            self.assertEqual(cap.active_limit('sample', self.repo, 1, 1), 1)
            with self.assertRaisesRegex(RuntimeError, 'limit'):
                self.launch('denied')
        result, code = self.launch('first')
        self.assertEqual(code, 0)
        self.assertEqual(result['awo_dispatch']['state'], 'worktree_only')
        self.assertEqual(len(awo_audit.records(self.repo)), 2)
        self.assertIsNone(cap.read(self.repo)['reservation'])
        with self.assertRaisesRegex(RuntimeError, 'limit'):
            self.launch('overflow')
        self.assertEqual(self.conf.read_bytes(), original)
        self.command('release', 'sample')
        self.assertEqual(cap.read(self.repo)['remaining_worktrees'], 2)
        self.assertEqual(self.conf.read_bytes(), original)

    def test_config_edits_disable_overlay_and_release_preserves_them(self):
        self.grant()
        changed = self.conf.read_bytes() + b'    description: edited\n'
        self.conf.write_bytes(changed)
        self.assertEqual(cap.active_limit('sample', self.repo, 1, 1), 1)
        self.command('release', 'sample')
        self.assertEqual(self.conf.read_bytes(), changed)
        self.assertNotEqual(cap.read(self.repo)['config'], cap.read(self.repo)['config_at_release'])

    def test_unknown_creation_persists_and_retries_fail_closed(self):
        self.grant()
        _, code = self.launch('uncertain', fail=True)
        self.assertEqual(code, 3)
        reservation = cap.read(self.repo)['reservation']
        self.assertEqual(reservation['task'], 'uncertain')
        with self.assertRaisesRegex(RuntimeError, '미확인'):
            self.launch('retry')
        with self.assertRaisesRegex(RuntimeError, 'unverified'):
            self.command('release', 'sample')
        self.assertEqual(cap.read(self.repo)['reservation'], reservation)

    def test_pending_reservation_blocks_even_after_manual_limit_increase(self):
        self.grant()
        cap.reserve('sample', self.repo, 1, awo_audit.records(self.repo), 'uncertain')
        self.conf.write_text(self.conf.read_text().replace('max_worktrees: 1', 'max_worktrees: 2'))
        with self.assertRaisesRegex(RuntimeError, 'reservation outcome unverified'):
            self.launch('another')
        self.assertEqual(len(awo_audit.records(self.repo)), 1)

    def test_project_lock_serializes_distinct_processes(self):
        self.grant(1)
        ready, release = multiprocessing.Event(), multiprocessing.Event()
        p = multiprocessing.Process(target=hold_lock, args=(self.repo, ready, release))
        p.start()
        try:
            self.assertTrue(ready.wait(5))
            with self.assertRaisesRegex(RuntimeError, 'AWO'):
                self.launch('competing')
            self.assertEqual(len(awo_audit.records(self.repo)), 1)
        finally:
            release.set()
            p.join(5)
        self.assertEqual(p.exitcode, 0)
        _, code = self.launch('competing')
        self.assertEqual(code, 0)
        self.assertEqual(len(awo_audit.records(self.repo)), 2)

    def test_run_current_requires_current_coordinator_and_terminal(self):
        self.identity.stop()
        response = {'ok': True, 'result': {'run': {'id': 'run_actual', 'coordinator_handle': 'term_owner'}}, '_meta': {'runtimeId': 'r'}}
        proc = subprocess.CompletedProcess([], 0, json.dumps(response), '')
        with patch.object(cap.subprocess, 'run', return_value=proc):
            self.assertEqual(cap.owner()['run'], 'run_actual')
            with patch.dict(os.environ, {'ORCA_TERMINAL_HANDLE': 'term_other'}):
                with self.assertRaisesRegex(RuntimeError, 'cannot be verified'):
                    cap.owner()
            response['result']['run'] = None
            proc.stdout = json.dumps(response)
            with self.assertRaisesRegex(RuntimeError, 'cannot be verified'):
                cap.owner()
        self.identity.start()

    def test_rebind_requires_same_run_and_host(self):
        self.grant()
        updated = {**self.caller, 'coordinator': 'new_terminal', 'runtime': 'new_runtime'}
        with patch.object(cap, 'owner', return_value=updated):
            self.assertEqual(cap.active_limit('sample', self.repo, 1, 1), 1)
            self.command('rebind', 'sample')
            self.assertEqual(cap.active_limit('sample', self.repo, 1, 1), 3)
        with patch.object(cap, 'owner', return_value={**updated, 'run': 'run_other'}):
            with self.assertRaisesRegex(RuntimeError, 'same Run'):
                self.command('rebind', 'sample')
        with patch.object(cap, 'owner', return_value={**updated, 'host_id': 'node_b'}):
            with self.assertRaisesRegex(RuntimeError, 'same Run'):
                self.command('rebind', 'sample')

    def test_project_and_expiry_fence_overlay(self):
        self.grant()
        self.assertEqual(cap.active_limit('other_project', self.repo, 1, 1), 1)
        state = cap.read(self.repo)
        state['expires'] = '2000-01-01T00:00:00+00:00'
        cap.save(self.repo, state)
        self.assertEqual(cap.active_limit('sample', self.repo, 1, 1), 1)
        self.command('release', 'sample')

    def test_request_and_task_start_use_the_same_lease(self):
        self.grant(2)
        current = {}
        def fake_run(argv, *args, **kwargs):
            if argv[0].endswith('orca-repo-id.sh'):
                return subprocess.CompletedProcess(argv, 0, stdout='test-repo\n', stderr='')
            return self.original_run(argv, *args, **kwargs)
        def fake_orca(*argv):
            if argv[:2] == ('terminal', 'show'):
                return {'ok': True, 'result': {'terminal': {'handle': 'term_fake', 'connected': True,
                        'agentIdentity': 'codex', 'worktreePath': current['path'], 'branch': current['branch']}}}
            name = argv[argv.index('--name') + 1]
            path = self.root / name
            self.git('worktree', 'add', '-b', 'codex/' + name, str(path), 'main')
            current.update(path=str(path), branch='codex/' + name)
            return {'ok': True, 'result': {'path': str(path), 'startupTerminal': {'handle': 'term_fake'}}}
        with patch.object(awo_start.subprocess, 'run', side_effect=fake_run), patch.object(awo_start, 'orca', side_effect=fake_orca):
            project = awo_request.registry()['sample']
            path, rows, file = awo_request.inspect(project)
            args = argparse.Namespace(goal='request goal', worktree=None, new_goal=True, task='request-goal', agent='none')
            self.assertEqual(awo_request.execute(args, 'sample', project, path, rows, file)['action'], 'create')
            output = StringIO()
            with patch.object(sys, 'argv', ['awo', 'task', 'add', 'sample', 'task start goal', '--json']), redirect_stdout(output):
                self.assertEqual(awo_lifecycle.main(), 0)
            task_id = json.loads(output.getvalue())['id']
            with patch.object(sys, 'argv', ['awo', 'task', 'start', 'sample', task_id, '--agent', 'codex', '--json']), redirect_stdout(StringIO()):
                self.assertEqual(awo_lifecycle.main(), 0)
        self.assertEqual(len(awo_audit.records(self.repo)), 3)
        self.assertEqual(len(cap.read(self.repo)['completed']), 2)

    def test_reconcile_requires_matching_reconciled_dispatch(self):
        self.grant()
        self.launch('uncertain', fail=True)
        with self.assertRaisesRegex(RuntimeError, 'first reconcile'):
            self.command('reconcile', 'sample')
        path = self.root / 'uncertain'
        self.git('worktree', 'add', '-b', 'codex/uncertain', str(path), 'main')
        dispatch_file = self.repo / '.git/awo/dispatch.json'
        intent = json.loads(dispatch_file.read_text())
        intent.update(state='reconciled', path=str(path), registration_pending=False)
        dispatch_file.write_text(json.dumps(intent))
        self.command('reconcile', 'sample')
        self.assertIsNone(cap.read(self.repo)['reservation'])
        self.command('release', 'sample')


if __name__ == '__main__':
    unittest.main()
