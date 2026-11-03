"""Session coverage must be explicit before absence can authorize cleanup."""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import awo_lifecycle as life


class SessionScopeTests(unittest.TestCase):
    def test_complete_scope_is_known(self):
        data = {'terminals': [], 'totalCount': 0, 'truncated': False,
                'hostScope': {'hostIds': ['local', 'remote'], 'omittedHostIds': []}}
        with patch.object(life, 'orca', return_value={'result': data}):
            self.assertEqual(life.session_snapshot()['state'], 'known')
        data.update(terminals=[{'handle': 't1', 'worktreePath': '/tmp/task', 'executionHostId': 'remote'}], totalCount=1)
        with patch.object(life, 'orca', return_value={'result': data}):
            self.assertEqual(life.session_snapshot()['state'], 'known')

    def test_incomplete_or_malformed_scope_is_unknown(self):
        base = {'terminals': [], 'totalCount': 0, 'truncated': False}
        scopes = [None, {}, {'hostIds': ['local']}, {'hostIds': ['local'], 'omittedHostIds': ['remote']},
                  {'hostIds': ['local'], 'omittedHostIds': None},
                  {'hostIds': [], 'omittedHostIds': []}, {'hostIds': ['remote'], 'omittedHostIds': []},
                  {'hostIds': ['local', 'local'], 'omittedHostIds': []},
                  {'hostIds': ['local', {}], 'omittedHostIds': []},
                  {'hostIds': ['local'], 'omittedHostIds': [], 'partial': True},
                  {'hostIds': ['local'], 'omittedHostIds': 'unknown'}]
        for scope in scopes:
            with self.subTest(scope=scope), patch.object(life, 'orca', return_value={'result': {**base, 'hostScope': scope}}):
                self.assertEqual(life.session_snapshot()['state'], 'unknown')
        with patch.object(life, 'orca', return_value={'result': base}):
            self.assertEqual(life.session_snapshot()['state'], 'unknown')

    def test_unproven_completeness_or_malformed_rows_is_unknown(self):
        scope = {'hostIds': ['local'], 'omittedHostIds': []}
        cases = [
            {'terminals': [], 'truncated': False},
            {'terminals': [], 'totalCount': 0},
            {'terminals': [], 'totalCount': True, 'truncated': False},
            {'terminals': [], 'totalCount': 1, 'truncated': False},
            {'terminals': [], 'totalCount': 0, 'truncated': True},
            {'terminals': [], 'totalCount': 0, 'truncated': None},
            {'terminals': [{'handle': 10, 'worktreePath': '/tmp/task', 'executionHostId': 'local'}], 'totalCount': 1, 'truncated': False},
            {'terminals': [{'handle': 'x', 'worktreePath': 10, 'executionHostId': 'local'}], 'totalCount': 1, 'truncated': False},
            {'terminals': [{'handle': 'x', 'worktreePath': 'relative', 'executionHostId': 'local'}], 'totalCount': 1, 'truncated': False},
            {'terminals': [{'handle': 'x', 'worktreePath': '/tmp/a', 'executionHostId': 'local'}, {'handle': 'x', 'worktreePath': '/tmp/b', 'executionHostId': 'local'}], 'totalCount': 2, 'truncated': False},
            {'terminals': [{'handle': 'x', 'worktreePath': '/tmp/a'}], 'totalCount': 1, 'truncated': False},
            {'terminals': [{'handle': 'x', 'worktreePath': '/tmp/a', 'executionHostId': 'remote'}], 'totalCount': 1, 'truncated': False},
        ]
        for value in cases:
            with self.subTest(value=value), patch.object(life, 'orca', return_value={'result': {**value, 'hostScope': scope}}):
                self.assertEqual(life.session_snapshot()['state'], 'unknown')


if __name__ == '__main__':
    unittest.main()
