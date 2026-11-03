"""Regression coverage for config changes before the project lock is acquired."""
import argparse
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import awo_request


class CapacitySnapshotTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.repo = root / 'repo'
        self.config = root / 'projects.yaml'
        env = {**os.environ, 'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_NOSYSTEM': '1',
               'GIT_AUTHOR_NAME': 'Test', 'GIT_COMMITTER_NAME': 'Test',
               'GIT_AUTHOR_EMAIL': 'test@example.invalid', 'GIT_COMMITTER_EMAIL': 'test@example.invalid'}
        subprocess.run(['git', 'init', '-b', 'main', str(self.repo)], env=env, check=True, capture_output=True)
        subprocess.run(['git', '-C', str(self.repo), 'commit', '--allow-empty', '-m', 'base'], env=env, check=True, capture_output=True)
        self.environment = patch.dict(os.environ, {**env, 'AWO_PROJECTS_FILE': str(self.config)})
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.write_config(2)
        self.project = awo_request.registry()['sample']
        self.path, self.rows, self.file = awo_request.inspect(self.project)
        self.args = argparse.Namespace(goal='independent work', worktree=None, new_goal=True,
                                       task='independent', agent='none')

    def write_config(self, limit, base='main', path=None):
        self.config.write_text(f'projects:\n  sample:\n    path: "{path or self.repo}"\n'
                               f'    base_ref: "{base}"\n    max_worktrees: {limit}\n')

    def test_reduced_limit_is_read_under_lock_and_counts_primary(self):
        self.write_config(1)
        with patch('awo_start.dispatch') as dispatch:
            result = awo_request.execute(self.args, 'sample', self.project, self.path, self.rows, self.file)
        self.assertEqual(result['action'], 'blocked')
        self.assertIn('(1/1)', result['reason'])
        dispatch.assert_not_called()
        self.assertIn('max_worktrees: 1', self.config.read_text())

    def test_changed_base_or_path_refuses_before_creation(self):
        for change in ({'base': 'other'}, {'path': self.repo.parent}):
            with self.subTest(change=change):
                self.write_config(2, **change)
                with patch('awo_start.dispatch') as dispatch:
                    with self.assertRaisesRegex(RuntimeError, 'changed while acquiring the lock'):
                        awo_request.execute(self.args, 'sample', self.project, self.path, self.rows, self.file)
                dispatch.assert_not_called()


if __name__ == '__main__':
    unittest.main()
