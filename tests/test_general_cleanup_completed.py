"""General cleanup must share completed-task review and live-use gates."""
import contextlib
import io
import json
import os
import subprocess
import sys
import unittest
from unittest.mock import patch

import test_completed_cleanup as fixtures

completion = fixtures.completion
audit = completion.audit


class GeneralCleanupTests(unittest.TestCase):
    def setUp(self):
        self.case = fixtures.CompletedCleanupTests(methodName='test_local_main_contains_unpushed_work')
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.case.prepare()
        self.f = self.case.fixture
        self.path = self.case.path

    def cleanup(self, *args, processes_absent=True):
        output = io.StringIO()
        argv = ['awo_audit.py', 'cleanup', 'secretary', *args, '--json']
        with patch.dict(os.environ, self.f.env), patch.object(sys, 'argv', argv), \
                patch.object(completion, 'processes_absent', return_value=processes_absent), \
                contextlib.redirect_stdout(output):
            code = audit.main()
        return code, json.loads(output.getvalue())

    def test_targeted_reviewed_completed_task_uses_local_main(self):
        code, data = self.cleanup('--worktree', str(self.path), '--apply', '--reviewed-cleanup', '--processes-checked')
        self.assertEqual(code, 0, data)
        self.assertFalse(self.path.exists())
        self.assertTrue(data['worktrees'][0]['removed'])
        self.assertEqual(data['worktrees'][0]['removal_base'], 'refs/heads/main')
        self.assertEqual(data['worktrees'][0]['classification'], 'SAFE_CLEANUP')

    def test_main_tracked_assets_do_not_block_completed_cleanup(self):
        for name in ('docs/assets/awo-mark.svg','logs/.gitkeep'):
            file=self.path/name; file.parent.mkdir(parents=True,exist_ok=True); file.write_text('tracked fixture')
        self.f.run_cmd('git','-C',str(self.path),'add','docs/assets/awo-mark.svg','logs/.gitkeep')
        self.f.run_cmd('git','-C',str(self.path),'commit','-m','tracked assets')
        self.f.git('merge','--ff-only','existing')
        self.f.finish(self.case.task,'--apply','--validate','true')
        code,data=self.cleanup('--worktree',str(self.path),'--apply','--reviewed-cleanup','--processes-checked')
        self.assertEqual(code,0,data); self.assertFalse(self.path.exists())
        self.assertTrue((self.f.repo/'docs/assets/awo-mark.svg').exists())
        self.assertTrue((self.f.repo/'logs/.gitkeep').exists())

    def test_herdr_task_requires_absent_herdr_and_orca_sessions(self):
        file=self.f.repo/'.git/awo/tasks.json'; tasks=json.loads(file.read_text())
        tasks[0]['execution_manager']='herdr'; file.write_text(json.dumps(tasks))
        active={'state':'known','terminals':[{'worktreePath':str(self.path/'subdir'),'handle':'herdr:t1:foreground','connected':True}]}
        with patch.object(fixtures.life,'herdr_session_snapshot',return_value=active):
            code,_=self.cleanup('--worktree',str(self.path),'--apply','--reviewed-cleanup','--processes-checked')
        self.assertEqual(code,1); self.assertTrue(self.path.exists())
        with patch.object(fixtures.life,'herdr_session_snapshot',return_value={'state':'unknown','terminals':[]}):
            code,_=self.cleanup('--worktree',str(self.path),'--apply','--reviewed-cleanup','--processes-checked')
        self.assertEqual(code,1); self.assertTrue(self.path.exists())
        with patch.object(fixtures.life,'herdr_session_snapshot',return_value={'state':'known','terminals':[]}):
            code,data=self.cleanup('--worktree',str(self.path),'--apply','--reviewed-cleanup','--processes-checked')
        self.assertEqual(code,0,data); self.assertFalse(self.path.exists())

    def test_unpushed_local_main_preview_requires_review_not_push(self):
        code, data = self.cleanup('--worktree', str(self.path))
        self.assertEqual(code, 0, data)
        self.assertEqual(data['base_ref'], 'refs/heads/main')
        self.assertEqual(data['worktrees'][0]['classification'], 'REVIEW_REQUIRED')
        self.assertTrue(self.path.exists())

    def test_real_cli_removes_verified_unheld_completed_worktree(self):
        if not completion.processes_absent(str(self.path)):
            self.skipTest('lsof cannot prove the temporary path is unheld')
        result = self.f.cli('cleanup', 'secretary', '--worktree', str(self.path), '--apply',
                            '--reviewed-cleanup', '--processes-checked', '--json')
        self.assertTrue(json.loads(result.stdout)['worktrees'][0]['removed'])
        self.assertFalse(self.path.exists())

    def test_task_finish_cli_reviewed_parser_and_cleanup(self):
        if not completion.processes_absent(str(self.path)):
            self.skipTest('lsof cannot prove the temporary path is unheld')
        result = self.f.cli('task', 'finish', 'secretary', self.case.task['id'], '--apply', '--cleanup',
                            '--reviewed-cleanup', '--processes-checked', '--json')
        self.assertEqual(json.loads(result.stdout)['cleanup']['state'], 'removed')
        self.assertFalse(self.path.exists())

    def test_cleanup_uses_local_main_without_remote(self):
        self.f.git('remote', 'remove', 'origin')
        code, data = self.cleanup('--worktree', str(self.path), '--apply', '--reviewed-cleanup', '--processes-checked')
        self.assertEqual(code, 0, data)
        self.assertEqual(data['base_ref'], 'refs/heads/main')
        self.assertEqual(data['configured_base_ref'], 'origin/main')
        self.assertFalse(self.path.exists())

    def test_old_completed_task_cannot_bypass_review_single_or_bulk(self):
        for selection in (('--worktree', str(self.path)), ('--all-safe',)):
            for partial in ((), ('--reviewed-cleanup',), ('--processes-checked',)):
                with self.subTest(selection=selection, partial=partial), contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as result:
                        self.cleanup(*selection, '--apply', *partial)
                    self.assertNotEqual(result.exception.code, 0)
                    self.assertTrue(self.path.exists())

    def test_internal_bulk_helper_requires_both_confirmations(self):
        for reviewed, processes in ((False, False), (True, False), (False, True), ('yes', True)):
            with self.subTest(reviewed=reviewed, processes=processes):
                with self.assertRaisesRegex(RuntimeError, 'review and process'):
                    audit.cleanup_completed('secretary', str(self.f.repo), str(self.f.repo), [],
                                            reviewed=reviewed, processes_checked=processes)

    def test_bulk_preserves_worktree_without_completed_task(self):
        other = self.f.root / 'other'
        self.f.git('worktree', 'add', '-b', 'other', str(other))
        code, data = self.cleanup('--all-safe', '--apply', '--reviewed-cleanup', '--processes-checked')
        self.assertEqual(code, 1)
        self.assertFalse(self.path.exists())
        self.assertTrue(other.exists())
        row = next(r for r in data['worktrees'] if r['path'] == str(other))
        self.assertTrue(row['cleanup_failed'])
        self.assertEqual(row['classification'], 'BLOCKED')

    def test_ambiguous_task_binding_is_preserved(self):
        file = self.f.repo / '.git/awo/tasks.json'
        tasks = json.loads(file.read_text())
        duplicate = dict(tasks[0], id='other-task')
        tasks.append(duplicate)
        file.write_text(json.dumps(tasks))
        code, data = self.cleanup('--worktree', str(self.path), '--apply', '--reviewed-cleanup', '--processes-checked')
        self.assertEqual(code, 1, data)
        self.assertTrue(self.path.exists())

    def test_reviewed_does_not_override_live_session(self):
        self.f.env['TEST_TERMINALS'] = json.dumps({'terminals': [
            {'handle': 'other', 'worktreePath': str(self.path), 'connected': True}]})
        code, data = self.cleanup('--all-safe', '--apply', '--reviewed-cleanup', '--processes-checked')
        self.assertEqual(code, 1, data)
        self.assertTrue(self.path.exists())
        self.assertEqual(next(r for r in data['worktrees'] if r['path'] == str(self.path))['classification'], 'BLOCKED')

    def test_unavailable_session_listing_fails_closed(self):
        self.f.env['TEST_TERMINALS'] = 'not-json'
        code, data = self.cleanup('--worktree', str(self.path), '--apply', '--reviewed-cleanup', '--processes-checked')
        self.assertEqual(code, 1, data)
        self.assertTrue(self.path.exists())

    def test_omitted_remote_host_blocks_single_and_bulk(self):
        self.f.env['TEST_TERMINALS'] = json.dumps({
            'terminals': [], 'totalCount': 0, 'truncated': False,
            'hostScope': {'hostIds': ['local'], 'omittedHostIds': ['offline-host']}})
        for selection in (('--worktree', str(self.path)), ('--all-safe',)):
            with self.subTest(selection=selection):
                code, data = self.cleanup(*selection, '--apply', '--reviewed-cleanup', '--processes-checked')
                self.assertEqual(code, 1, data)
                self.assertTrue(self.path.exists())

    def test_omitted_remote_host_blocks_task_finish(self):
        self.f.env['TEST_TERMINALS'] = json.dumps({
            'terminals': [], 'totalCount': 0, 'truncated': False,
            'hostScope': {'hostIds': ['local'], 'omittedHostIds': ['offline-host']}})
        result = self.f.cli('task', 'finish', 'secretary', self.case.task['id'], '--apply', '--cleanup',
                            '--reviewed-cleanup', '--processes-checked', '--json')
        self.assertEqual(json.loads(result.stdout)['cleanup']['last_attempt']['state'], 'pending')
        self.assertTrue(self.path.exists())

    def test_real_cli_refuses_active_session_for_single_and_bulk(self):
        self.f.env['TEST_TERMINALS'] = json.dumps({'terminals': [
            {'handle': 'other', 'worktreePath': str(self.path), 'connected': True}]})
        for selection in (('--worktree', str(self.path)), ('--all-safe',)):
            with self.subTest(selection=selection):
                result = self.f.cli('cleanup', 'secretary', *selection, '--apply',
                                    '--reviewed-cleanup', '--processes-checked', success=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertTrue(self.path.exists())

    def test_real_cli_refuses_a_process_in_worktree(self):
        process = subprocess.Popen([sys.executable, '-c',
                                    'import time; print("ready", flush=True); time.sleep(30)'],
                                   cwd=self.path, stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(process.stdout.readline().strip(), 'ready')
            result = self.f.cli('cleanup', 'secretary', '--worktree', str(self.path), '--apply',
                                '--reviewed-cleanup', '--processes-checked', success=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertTrue(self.path.exists())
        finally:
            process.terminate()
            process.wait(timeout=5)
            process.stdout.close()

    def test_reviewed_does_not_override_live_process(self):
        code, data = self.cleanup('--worktree', str(self.path), '--apply', '--reviewed-cleanup', '--processes-checked', processes_absent=False)
        self.assertEqual(code, 1, data)
        self.assertTrue(self.path.exists())

    def test_validation_snapshot_change_preserves_work(self):
        (self.path / 'code.txt').write_text('new user data')
        for selection in (('--worktree', str(self.path)), ('--all-safe',)):
            with self.subTest(selection=selection):
                code, data = self.cleanup(*selection, '--apply', '--reviewed-cleanup', '--processes-checked')
                self.assertEqual(code, 1, data)
                self.assertEqual((self.path / 'code.txt').read_text(), 'new user data')

    def test_completed_task_ignored_data_refuses_cleanup(self):
        (self.f.repo / '.git/info/exclude').write_text('private.secret\n')
        secret = self.path / 'private.secret'
        secret.write_bytes(b'private fixture')
        for selection in (('--worktree', str(self.path)), ('--all-safe',)):
            with self.subTest(selection=selection):
                code, data = self.cleanup(*selection, '--apply', '--reviewed-cleanup', '--processes-checked')
                self.assertEqual(code, 1, data)
                self.assertEqual(secret.read_bytes(), b'private fixture')

    def test_exact_target_preserves_another_completed_task(self):
        other = self.f.root / 'other-completed'
        self.f.git('worktree', 'add', '-b', 'other-completed', str(other))
        task = self.f.obj('task', 'import', 'secretary', '다른 완료 작업', '--worktree', str(other))
        self.f.finish(task, '--apply', '--validate', 'true')
        code, data = self.cleanup('--worktree', str(self.path), '--apply', '--reviewed-cleanup', '--processes-checked')
        self.assertEqual(code, 0, data)
        self.assertFalse(self.path.exists())
        self.assertTrue(other.exists())
        self.assertEqual((other / 'code.txt').read_text(), 'local work\n')

    def test_finish_preview_does_not_suggest_unguarded_cleanup(self):
        preview = self.f.finish(self.case.task, '--cleanup')
        command = preview['cleanup']['command']
        self.assertEqual(command[:3], ['awo', 'task', 'finish'])
        self.assertIn('--reviewed-cleanup', command)
        self.assertIn('--processes-checked', command)


if __name__ == '__main__':
    unittest.main()
