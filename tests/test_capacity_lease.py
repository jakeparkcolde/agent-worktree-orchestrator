"""Run capacity integration tests: temporary repositories and in-process Orca doubles."""
import argparse
import hashlib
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
        self.audit = patch.object(cap, 'emit')
        self.audit.start()
        self.addCleanup(self.audit.stop)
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

    def test_prepared_creation_absence_reconciles_without_a_folder(self):
        self.grant()
        with patch.object(cap, 'mark_submitted', side_effect=RuntimeError('simulated crash')):
            with self.assertRaisesRegex(RuntimeError, 'simulated crash'):
                self.launch('not-sent')
        self.assertEqual(cap.read(self.repo)['reservation']['phase'], 'prepared')
        with patch.object(cap, 'worker_evidence', return_value=[]):
            self.command('reconcile', 'sample', '--absent')
        self.assertIsNone(cap.read(self.repo)['reservation'])
        intent = json.loads((self.repo / '.git/awo/dispatch.json').read_text())
        self.assertEqual(intent['state'], 'reconciled')
        self.assertEqual(intent['capacity_absence']['result'], 'not_submitted')
        _, code = self.launch('next-task')
        self.assertEqual(code, 0)

    def test_submitted_or_changed_git_state_cannot_be_declared_absent(self):
        self.grant()
        self.launch('uncertain', fail=True)
        with patch.object(cap, 'worker_evidence', return_value=[]):
            with self.assertRaisesRegex(RuntimeError, 'may have been submitted'):
                self.command('reconcile', 'sample', '--absent')
        state = cap.read(self.repo)
        state['reservation']['phase'] = 'prepared'
        cap.save(self.repo, state)
        self.git('worktree', 'add', '-b', 'other', str(self.root / 'other'), 'main')
        with patch.object(cap, 'worker_evidence', return_value=[]):
            with self.assertRaisesRegex(RuntimeError, 'absence cannot be established'):
                self.command('reconcile', 'sample', '--absent')
        self.assertIsNotNone(cap.read(self.repo)['reservation'])

    def test_expired_foreign_run_recovery_preserves_live_worktree(self):
        self.grant()
        self.git('worktree', 'add', '-b', 'old-worker', str(self.root / 'old-worker'), 'main')
        state = cap.read(self.repo)
        state['expires'] = '2000-01-01T00:00:00+00:00'
        cap.save(self.repo, state)
        new = {**self.caller, 'run': 'run_new', 'coordinator': 'term_new'}
        workers = [{'dispatch': 'ctx_old', 'verdict': 'live', 'workspace': str(self.root / 'old-worker')}]
        config_before = self.conf.read_bytes()
        with patch.object(cap, 'owner', return_value=new), patch.object(cap, 'worker_evidence', return_value=workers):
            self.command('recover', 'sample')
            self.assertEqual(cap.read(self.repo)['status'], 'released')
            self.assertEqual(cap.read(self.repo)['recovery']['workers'], workers)
            self.grant(1)
        self.assertTrue((self.root / 'old-worker').is_dir())
        self.assertEqual(self.conf.read_bytes(), config_before)
        self.assertEqual(len(awo_audit.records(self.repo)), 2)

    def test_recovery_refuses_active_or_unverifiable_prior_run(self):
        self.grant()
        new = {**self.caller, 'run': 'run_new', 'coordinator': 'term_new'}
        with patch.object(cap, 'owner', return_value=new):
            with self.assertRaisesRegex(RuntimeError, 'expired lease'):
                self.command('recover', 'sample')
            state = cap.read(self.repo)
            state['expires'] = '2000-01-01T00:00:00+00:00'
            cap.save(self.repo, state)
            with patch.object(cap, 'worker_evidence', side_effect=RuntimeError('unverifiable')):
                with self.assertRaisesRegex(RuntimeError, 'unverifiable'):
                    self.command('recover', 'sample')
        self.assertEqual(cap.read(self.repo)['status'], 'active')

    def test_expired_prepared_reservation_can_be_recovered_by_new_run(self):
        self.grant()
        with patch.object(cap, 'mark_submitted', side_effect=RuntimeError('simulated crash')):
            with self.assertRaisesRegex(RuntimeError, 'simulated crash'):
                self.launch('not-sent')
        state = cap.read(self.repo)
        state['expires'] = '2000-01-01T00:00:00+00:00'
        cap.save(self.repo, state)
        new = {**self.caller, 'run': 'run_new', 'coordinator': 'term_new'}
        with patch.object(cap, 'owner', return_value=new), patch.object(cap, 'worker_evidence', return_value=[]):
            self.command('recover', 'sample')
        state = cap.read(self.repo)
        self.assertEqual(state['status'], 'released')
        self.assertIsNone(state['reservation'])
        self.assertEqual(state['audit'][-1]['run'], 'run_new')
        self.assertEqual(state['recovery']['absence']['result'], 'not_submitted')

    def test_worker_evidence_rejects_incomplete_or_unverifiable_results(self):
        show = {'ok': True, 'result': {'run': {'id': 'run_old', 'created_at': '2026-01-02T00:00:00Z'},
                'removedWork': {'coverage': 'complete', 'activeWorkersAtRemoval': 0,
                                'recordedSince': '2026-01-01T00:00:00Z'}}}
        row = {'runId': 'run_old', 'dispatchId': 'ctx_old', 'projection': {
            'liveness': {'verdict': 'live'}, 'workspace': {'id': '/tmp/worker'}, 'evidence': {'liveStatus': 'fresh'}}}
        listing = {'ok': True, 'result': {'scope': {'run': 'run_old'}, 'workers': [row],
                                         'page': {'hasMore': False, 'total': 1}}}
        def response(argv, **kwargs):
            data = show if argv[2] == 'run-show' else listing
            return subprocess.CompletedProcess(argv, 0, json.dumps(data), '')
        with patch.object(cap.subprocess, 'run', side_effect=response):
            self.assertEqual(cap.worker_evidence('run_old')[0]['verdict'], 'live')
            row['projection']['liveness']['verdict'] = 'unverifiable'
            with self.assertRaisesRegex(RuntimeError, 'unverifiable'):
                cap.worker_evidence('run_old')
            row['projection']['liveness']['verdict'] = 'live'
            listing['result']['page']['total'] = 2
            with self.assertRaisesRegex(RuntimeError, 'incomplete'):
                cap.worker_evidence('run_old')

    def test_run_audit_outbox_survives_failure_and_retries_same_event(self):
        with patch.object(cap, 'emit', side_effect=RuntimeError('offline')):
            with self.assertRaisesRegex(RuntimeError, 'state was saved'):
                self.grant()
        state = cap.read(self.repo)
        event = state['audit'][0]
        self.assertFalse(event['delivered'])
        with patch.object(cap, 'emit') as emit:
            self.command('sync', 'sample')
            self.assertEqual(emit.call_args.args[0]['id'], event['id'])
        self.assertTrue(cap.read(self.repo)['audit'][0]['delivered'])

    def test_audit_delivery_targets_responsible_run_with_stable_request(self):
        self.audit.stop()
        event = {'id': 'event-stable', 'run': 'run_responsible', 'action': 'release'}
        result = subprocess.CompletedProcess([], 0, '{"ok": true}', '')
        with patch.object(cap.subprocess, 'run', return_value=result) as command:
            cap.emit(event)
        argv = command.call_args.args[0]
        self.assertEqual(argv[argv.index('--to') + 1], 'run:run_responsible')
        self.assertEqual(argv[argv.index('--retry-request') + 1], 'event-stable')
        self.audit.start()

    def manual_flags(self):
        file = self.repo / '.git/awo/dispatch.json'
        digest = hashlib.sha256(file.read_bytes()).hexdigest()
        flags = ['--manual-evidence', 'Reviewed Orca requests, process exit, Git worktrees, and worker inventory.',
                 '--confirm-stopped', '--confirm-absent', '--confirm-workers', '--dispatch-sha256', digest]
        reservation = cap.read(self.repo).get('reservation')
        if reservation:
            flags += ['--reservation-id', reservation['id']]
        return flags

    def test_manual_reconcile_submitted_reservation_records_operator_evidence(self):
        self.grant()
        self.launch('uncertain', fail=True)
        flags = self.manual_flags()
        with patch.object(cap, 'worker_evidence', return_value=[]):
            self.command('reconcile', 'sample', *flags)
        state = cap.read(self.repo)
        self.assertIsNone(state['reservation'])
        evidence = state['manual_recoveries'][-1]
        self.assertEqual(evidence['kind'], 'operator_attested')
        self.assertEqual(evidence['worker_check']['state'], 'observed')
        self.assertIn('not independent Orca proof', evidence['limitation'])
        self.assertEqual(state['audit'][-1]['run'], self.caller['run'])
        self.assertEqual(json.loads((self.repo / '.git/awo/dispatch.json').read_text())['state'], 'reconciled')

    def test_manual_reconcile_pending_before_reservation(self):
        self.grant()
        with patch.object(cap, 'reserve', side_effect=RuntimeError('crash before reserve')):
            with self.assertRaisesRegex(RuntimeError, 'crash before reserve'):
                self.launch('not-reserved')
        self.assertIsNone(cap.read(self.repo)['reservation'])
        with patch.object(cap, 'worker_evidence', return_value=[]):
            self.command('reconcile', 'sample', *self.manual_flags())
        self.assertIsNone(cap.pending(self.repo))

    def test_manual_evidence_rejects_wrong_identity_and_existing_worker(self):
        self.grant()
        self.launch('uncertain', fail=True)
        flags = self.manual_flags()
        wrong = list(flags)
        wrong[wrong.index('--dispatch-sha256') + 1] = 'incorrect'
        with patch.object(cap, 'worker_evidence', return_value=[]):
            with self.assertRaisesRegex(RuntimeError, 'exact reviewed dispatch'):
                self.command('reconcile', 'sample', *wrong)
            with self.assertRaisesRegex(RuntimeError, 'all three'):
                self.command('reconcile', 'sample', '--manual-evidence', 'Reviewed all relevant resources carefully')
        workers = [{'dispatch': 'ctx_live', 'workspace': str(self.root / 'uncertain'), 'verdict': 'live'}]
        with patch.object(cap, 'worker_evidence', return_value=workers):
            with self.assertRaisesRegex(RuntimeError, 'matching worker exists'):
                self.command('reconcile', 'sample', *flags)
        self.assertIsNotNone(cap.read(self.repo)['reservation'])

    def test_deleted_old_run_manual_recovery_and_preserved_failed_audit(self):
        self.grant()
        self.launch('uncertain', fail=True)
        state = cap.read(self.repo)
        state['expires'] = '2000-01-01T00:00:00+00:00'
        state['audit'][0]['delivered'] = False
        cap.save(self.repo, state)
        old_event = state['audit'][0]['id']
        new = {**self.caller, 'run': 'run_new', 'coordinator': 'term_new'}
        def unavailable_old(event):
            if event['run'] == 'run_owner':
                raise RuntimeError('old Run deleted')
        with patch.object(cap, 'owner', return_value=new), patch.object(cap, 'emit', side_effect=unavailable_old), \
                patch.object(cap, 'worker_evidence', side_effect=RuntimeError('old Run unavailable')):
            self.command('recover', 'sample', *self.manual_flags())
            recovered = cap.read(self.repo)
            self.assertEqual(recovered['status'], 'released')
            self.assertEqual(recovered['recovery']['absence']['worker_check']['state'], 'unverifiable')
            self.grant(1)
            current = cap.read(self.repo)
            pending = [event for event in current['audit'] if not event['delivered']]
            self.assertEqual([event['id'] for event in pending], [old_event])
            self.assertTrue(current['audit'][-1]['delivered'])
            with self.assertRaisesRegex(RuntimeError, 'audit delivery is pending'):
                self.command('sync', 'sample')
        self.assertEqual(cap.read(self.repo)['status'], 'active')

    def test_manual_recovery_retries_after_dispatch_reconciled_but_before_release(self):
        self.grant()
        self.launch('uncertain', fail=True)
        state = cap.read(self.repo)
        state['expires'] = '2000-01-01T00:00:00+00:00'
        cap.save(self.repo, state)
        flags = self.manual_flags()
        new = {**self.caller, 'run': 'run_new', 'coordinator': 'term_new'}
        with patch.object(cap, 'owner', return_value=new), patch.object(cap, 'worker_evidence', return_value=[]):
            with patch.object(cap, 'record_decision', side_effect=RuntimeError('simulated crash')):
                with self.assertRaisesRegex(RuntimeError, 'simulated crash'):
                    self.command('recover', 'sample', *flags)
            self.assertEqual(cap.read(self.repo)['status'], 'active')
            self.assertIsNone(cap.pending(self.repo))
            self.command('recover', 'sample', *flags)
        self.assertEqual(cap.read(self.repo)['status'], 'released')

    def test_manual_recovery_retries_after_staging_before_dispatch_write(self):
        self.grant()
        self.launch('uncertain', fail=True)
        flags = self.manual_flags()
        original = cap.durable_save
        def crash_dispatch(path, value):
            if path.name == 'dispatch.json':
                raise OSError('simulated crash')
            return original(path, value)
        with patch.object(cap, 'worker_evidence', return_value=[]):
            with patch.object(cap, 'durable_save', side_effect=crash_dispatch):
                with self.assertRaisesRegex(OSError, 'simulated crash'):
                    self.command('reconcile', 'sample', *flags)
            self.assertIsNone(cap.read(self.repo)['reservation'])
            self.assertIsNotNone(cap.pending(self.repo))
            self.command('reconcile', 'sample', *flags)
        self.assertIsNone(cap.pending(self.repo))
        staged = [e for e in cap.read(self.repo)['audit'] if e['action'] == 'manual-recovery-evidence']
        self.assertEqual(len(staged), 1)
        self.assertTrue(staged[0]['delivered'])
        self.command('sync', 'sample')

    def test_manual_recover_retries_repeated_crashes_at_both_checkpoints(self):
        self.grant()
        self.launch('uncertain', fail=True)
        state = cap.read(self.repo)
        state['expires'] = '2000-01-01T00:00:00+00:00'
        cap.save(self.repo, state)
        flags = self.manual_flags()
        new = {**self.caller, 'run': 'run_new', 'coordinator': 'term_new'}
        original = cap.durable_save
        def crash_dispatch(path, value):
            if path.name == 'dispatch.json':
                raise OSError('dispatch crash')
            return original(path, value)
        with patch.object(cap, 'owner', return_value=new), patch.object(cap, 'worker_evidence', return_value=[]):
            for _ in range(3):
                with patch.object(cap, 'durable_save', side_effect=crash_dispatch):
                    with self.assertRaisesRegex(OSError, 'dispatch crash'):
                        self.command('recover', 'sample', *flags)
            self.assertEqual(len(cap.read(self.repo)['manual_recoveries']), 1)
            for _ in range(2):
                with patch.object(cap, 'record_decision', side_effect=RuntimeError('release crash')):
                    with self.assertRaisesRegex(RuntimeError, 'release crash'):
                        self.command('recover', 'sample', *flags)
            self.assertEqual(len(cap.read(self.repo)['manual_recoveries']), 1)
            self.command('recover', 'sample', *flags)
        self.assertEqual(cap.read(self.repo)['status'], 'released')

    def test_manual_reconcile_retries_repeated_crashes_and_is_idempotent(self):
        self.grant()
        self.launch('uncertain', fail=True)
        flags = self.manual_flags()
        original = cap.durable_save
        def crash_dispatch(path, value):
            if path.name == 'dispatch.json':
                raise OSError('dispatch crash')
            return original(path, value)
        with patch.object(cap, 'worker_evidence', return_value=[]):
            for _ in range(2):
                with patch.object(cap, 'durable_save', side_effect=crash_dispatch):
                    with self.assertRaisesRegex(OSError, 'dispatch crash'):
                        self.command('reconcile', 'sample', *flags)
            for _ in range(3):
                with patch.object(cap, 'record_decision', side_effect=RuntimeError('decision crash')):
                    with self.assertRaisesRegex(RuntimeError, 'decision crash'):
                        self.command('reconcile', 'sample', *flags)
            self.command('reconcile', 'sample', *flags)
            self.command('reconcile', 'sample', *flags)
            changed = list(flags)
            changed[changed.index('--manual-evidence') + 1] = 'A different set of purported verification facts.'
            with self.assertRaisesRegex(RuntimeError, 'previously verified'):
                self.command('reconcile', 'sample', *changed)
        state = cap.read(self.repo)
        self.assertEqual(len(state['manual_recoveries']), 1)
        self.assertEqual(sum(e['action'] == 'reconcile' for e in state['audit']), 1)

    def test_manual_recover_retries_after_release_with_undelivered_audit(self):
        self.grant()
        self.launch('uncertain', fail=True)
        state = cap.read(self.repo)
        state['expires'] = '2000-01-01T00:00:00+00:00'
        cap.save(self.repo, state)
        flags = self.manual_flags()
        new = {**self.caller, 'run': 'run_new', 'coordinator': 'term_new'}
        def flaky(event):
            if event['action'] == 'recover':
                raise RuntimeError('audit unavailable')
        with patch.object(cap, 'owner', return_value=new), patch.object(cap, 'worker_evidence', return_value=[]):
            with patch.object(cap, 'emit', side_effect=flaky):
                for _ in range(2):
                    with self.assertRaisesRegex(RuntimeError, 'audit delivery is pending'):
                        self.command('recover', 'sample', *flags)
            self.command('recover', 'sample', *flags)
            self.command('recover', 'sample', *flags)
        state = cap.read(self.repo)
        events = [e for e in state['audit'] if e['action'] == 'recover']
        self.assertEqual(len(events), 1)
        self.assertTrue(events[0]['delivered'])

    def test_manual_recover_existing_duplicate_evidence_uses_dispatch_record(self):
        self.grant()
        self.launch('uncertain', fail=True)
        state = cap.read(self.repo)
        state['expires'] = '2000-01-01T00:00:00+00:00'
        cap.save(self.repo, state)
        flags = self.manual_flags()
        new = {**self.caller, 'run': 'run_new', 'coordinator': 'term_new'}
        with patch.object(cap, 'owner', return_value=new), patch.object(cap, 'worker_evidence', return_value=[]):
            with patch.object(cap, 'record_decision', side_effect=RuntimeError('release crash')):
                with self.assertRaisesRegex(RuntimeError, 'release crash'):
                    self.command('recover', 'sample', *flags)
            state = cap.read(self.repo)
            duplicate = dict(state['manual_recoveries'][0], checked_at='2001-01-01T00:00:00+00:00')
            state['manual_recoveries'].append(duplicate)
            cap.save(self.repo, state)
            self.command('recover', 'sample', *flags)
        self.assertEqual(cap.read(self.repo)['status'], 'released')

    def test_no_identity_recover_reuses_evidence_across_interruptions_and_completion(self):
        self.grant()
        state = cap.read(self.repo)
        state['expires'] = '2000-01-01T00:00:00+00:00'
        cap.save(self.repo, state)
        flags = ['--manual-evidence', 'Reviewed old Run, process state, and worktree inventory in detail.',
                 '--confirm-stopped', '--confirm-absent', '--confirm-workers']
        new = {**self.caller, 'run': 'run_new', 'coordinator': 'term_new'}
        with patch.object(cap, 'owner', return_value=new), patch.object(cap, 'worker_evidence', return_value=[]):
            for _ in range(3):
                with patch.object(cap, 'record_decision', side_effect=RuntimeError('release crash')):
                    with self.assertRaisesRegex(RuntimeError, 'release crash'):
                        self.command('recover', 'sample', *flags)
            self.assertEqual(len(cap.read(self.repo)['manual_recoveries']), 1)
            self.command('recover', 'sample', *flags)
            self.command('recover', 'sample', *flags)
            changed = list(flags)
            changed[1] = 'Different facts which have not been used for this completed recovery.'
            with self.assertRaisesRegex(RuntimeError, 'evidence does not match'):
                self.command('recover', 'sample', *changed)
        state = cap.read(self.repo)
        self.assertEqual(state['status'], 'released')
        self.assertEqual(len(state['manual_recoveries']), 1)
        self.assertEqual(sum(e['action'] == 'recover' for e in state['audit']), 1)

    def test_no_identity_recover_supports_previous_duplicate_evidence(self):
        self.grant()
        state = cap.read(self.repo)
        state['expires'] = '2000-01-01T00:00:00+00:00'
        cap.save(self.repo, state)
        flags = ['--manual-evidence', 'Reviewed old Run, process state, and worktree inventory in detail.',
                 '--confirm-stopped', '--confirm-absent', '--confirm-workers']
        new = {**self.caller, 'run': 'run_new', 'coordinator': 'term_new'}
        with patch.object(cap, 'owner', return_value=new), patch.object(cap, 'worker_evidence', return_value=[]):
            with patch.object(cap, 'record_decision', side_effect=RuntimeError('release crash')):
                with self.assertRaisesRegex(RuntimeError, 'release crash'):
                    self.command('recover', 'sample', *flags)
            state = cap.read(self.repo)
            duplicate = dict(state['manual_recoveries'][0], checked_at='2001-01-01T00:00:00+00:00')
            state['manual_recoveries'].append(duplicate)
            cap.save(self.repo, state)
            self.command('recover', 'sample', *flags)
            self.command('recover', 'sample', *flags)
        self.assertEqual(cap.read(self.repo)['status'], 'released')

    def test_no_identity_recover_refuses_changed_worktrees_on_retry(self):
        self.grant()
        state = cap.read(self.repo)
        state['expires'] = '2000-01-01T00:00:00+00:00'
        cap.save(self.repo, state)
        flags = ['--manual-evidence', 'Reviewed old Run, process state, and worktree inventory in detail.',
                 '--confirm-stopped', '--confirm-absent', '--confirm-workers']
        new = {**self.caller, 'run': 'run_new', 'coordinator': 'term_new'}
        with patch.object(cap, 'owner', return_value=new), patch.object(cap, 'worker_evidence', return_value=[]):
            with patch.object(cap, 'record_decision', side_effect=RuntimeError('release crash')):
                with self.assertRaisesRegex(RuntimeError, 'release crash'):
                    self.command('recover', 'sample', *flags)
            self.git('worktree', 'add', '-b', 'another', str(self.root / 'another'), 'main')
            with self.assertRaisesRegex(RuntimeError, 'worktrees changed'):
                self.command('recover', 'sample', *flags)
        self.assertEqual(cap.read(self.repo)['status'], 'active')

    def test_no_identity_recover_retries_failed_release_audit(self):
        self.grant()
        state = cap.read(self.repo)
        state['expires'] = '2000-01-01T00:00:00+00:00'
        cap.save(self.repo, state)
        flags = ['--manual-evidence', 'Reviewed old Run, process state, and worktree inventory in detail.',
                 '--confirm-stopped', '--confirm-absent', '--confirm-workers']
        new = {**self.caller, 'run': 'run_new', 'coordinator': 'term_new'}
        def flaky(event):
            if event['action'] == 'recover':
                raise RuntimeError('audit unavailable')
        with patch.object(cap, 'owner', return_value=new), patch.object(cap, 'worker_evidence', return_value=[]):
            with patch.object(cap, 'emit', side_effect=flaky):
                for _ in range(2):
                    with self.assertRaisesRegex(RuntimeError, 'audit delivery is pending'):
                        self.command('recover', 'sample', *flags)
            self.command('recover', 'sample', *flags)
        events = [e for e in cap.read(self.repo)['audit'] if e['action'] == 'recover']
        self.assertEqual(len(events), 1)
        self.assertTrue(events[0]['delivered'])


if __name__ == '__main__':
    unittest.main()
