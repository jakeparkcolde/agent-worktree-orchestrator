"""Task-bound local-main cleanup, using only isolated temporary repositories."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

import test_lifecycle_completion as fixtures
from test_request import ROOT
sys.path.insert(0, str(ROOT / 'scripts'))
import awo_completion as completion
import awo_lifecycle as life


class CompletedCleanupTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.CompletionTests(methodName='test_finish_preview_is_read_only')
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.task, self.path = self.fixture.imported()

    def age(self):
        f = self.fixture
        f.cli('audit', 'secretary', '--json')
        state = f.repo / '.git/awo/worktrees.json'
        entries = json.loads(state.read_text())
        old = time.time() - 200 * 3600
        for value in entries.values():
            value.update(first_seen_at=old, last_activity_at=old)
        state.write_text(json.dumps(entries))
        gd = Path(f.run_cmd('git', '-C', str(self.path), 'rev-parse', '--absolute-git-dir').stdout.strip())
        for name in ('HEAD', 'index', 'logs/HEAD'):
            p = gd / name
            if p.exists():
                os.utime(p, (old, old))

    def finish(self, *, clear=True, reviewed=False):
        args = self.fixture.inprocess_args(self.task, validate=[], cleanup=True, processes_checked=True,
                                           reviewed_cleanup=reviewed)
        with patch.dict(os.environ, self.fixture.env), patch.object(completion, 'processes_absent', return_value=clear):
            return life.task_command(args)

    def prepare(self):
        f = self.fixture
        (self.path / 'code.txt').write_text('local work\n')
        f.run_cmd('git', '-C', str(self.path), 'commit', '-am', 'work')
        f.run_cmd('git', '-C', str(self.path), 'branch', '--set-upstream-to=origin/main')
        f.git('merge', '--ff-only', 'existing')
        f.finish(self.task, '--apply', '--validate', 'true')
        self.age()

    def test_local_main_contains_unpushed_work(self):
        self.prepare()
        result = self.finish(reviewed=True)
        self.assertFalse(self.path.exists(), result)
        self.assertEqual(result['cleanup']['state'], 'removed')
        self.assertEqual(result['integration']['base_ref'], 'refs/heads/main')
        self.assertTrue(self.fixture.git('rev-parse', '--verify', 'existing'))

    def test_old_work_without_review_assertion_is_never_removed(self):
        self.prepare()
        result = self.finish()
        self.assertTrue(self.path.exists())
        self.assertEqual(result['cleanup']['last_attempt']['state'], 'pending')
        self.assertIn('독립 검토', result['cleanup']['last_attempt']['reason'])

    def test_shared_removal_path_rejects_unreviewed_completed_mode(self):
        self.prepare()
        f = self.fixture
        with patch.dict(os.environ, f.env):
            candidate = completion.local_candidate('secretary', str(f.repo), str(self.path))
            self.assertEqual(candidate['classification'], 'SAFE_CLEANUP')
            with self.assertRaisesRegex(RuntimeError, 'independent review'):
                completion.audit.remove_checked(str(f.repo), 'refs/heads/main', candidate,
                                                str(f.repo), candidate['metadata'], (24, 72, 168),
                                                local_completed=True)
        self.assertTrue(self.path.exists())

    def test_reviewed_completion_can_clean_recent_work(self):
        self.fixture.finish(self.task, '--apply', '--validate', 'true')
        self.finish(reviewed=True)
        self.assertFalse(self.path.exists())
        saved = self.fixture.obj('task', 'show', 'secretary', self.task['id'])
        self.assertEqual(saved['finish']['cleanup']['review'], 'caller asserted independent review')

    def test_recent_work_stays_without_review_assertion(self):
        self.fixture.finish(self.task, '--apply', '--validate', 'true')
        self.finish()
        self.assertTrue(self.path.exists())

    def test_unknown_process_state_preserves_work(self):
        self.prepare()
        self.finish(clear=False, reviewed=True)
        self.assertTrue(self.path.exists())
        saved = self.fixture.obj('task', 'show', 'secretary', self.task['id'])
        self.assertEqual(saved['finish']['cleanup']['state'], 'pending')

    def test_real_process_with_worktree_cwd_is_detected(self):
        process = subprocess.Popen([sys.executable, '-c',
                                    'import time; print("ready", flush=True); time.sleep(30)'],
                                   cwd=self.path, stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(process.stdout.readline().strip(), 'ready')
            self.assertFalse(completion.processes_absent(str(self.path)))
        finally:
            process.terminate()
            process.wait(timeout=5)
            process.stdout.close()

    def test_live_session_preserves_work(self):
        self.prepare()
        self.fixture.env['TEST_TERMINALS'] = json.dumps({'terminals': [
            {'handle': 'other', 'worktreePath': str(self.path), 'connected': True}]})
        self.finish(reviewed=True)
        self.assertTrue(self.path.exists())

    def test_unmerged_work_preserved(self):
        (self.path / 'code.txt').write_text('not merged\n')
        self.fixture.run_cmd('git', '-C', str(self.path), 'commit', '-am', 'unmerged')
        self.fixture.finish(self.task, '--apply', '--validate', 'true')
        self.age()
        self.finish(reviewed=True)
        self.assertTrue(self.path.exists())
        self.assertEqual((self.path / 'code.txt').read_text(), 'not merged\n')

    def test_ignored_data_preserved(self):
        self.prepare()
        (self.fixture.repo / '.git/info/exclude').write_text('private.secret\n')
        (self.path / 'private.secret').write_text('preserve')
        self.finish(reviewed=True)
        self.assertEqual((self.path / 'private.secret').read_text(), 'preserve')

    def test_remove_error_keeps_attempt_for_reconciliation(self):
        self.prepare()
        original = completion.audit.git
        def fail_remove(path, *args, **kwargs):
            if args[:2] == ('worktree', 'remove'):
                raise RuntimeError('simulated removal failure')
            return original(path, *args, **kwargs)
        with patch.object(completion.audit, 'git', side_effect=fail_remove):
            self.finish(reviewed=True)
        saved = self.fixture.obj('task', 'show', 'secretary', self.task['id'])
        self.assertEqual(saved['finish']['cleanup']['state'], 'attempting')
        self.assertTrue(self.path.exists())
        self.assertIn('미확인', self.finish()['blocked'])


if __name__ == '__main__':
    unittest.main()
