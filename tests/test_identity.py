"""Identity and completion evidence comparisons require all non-device fields."""
import copy
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from awo_identity import identity_matches, audit_identity_matches
from awo_completion import snapshots_match, fields_match


class IdentityTests(unittest.TestCase):
    def test_identity_changes_and_exact_fallback(self):
        original = ['/git/dir', 1, 2, 3]
        for index in range(4):
            changed = original.copy()
            changed[index] = '/other' if index == 0 else changed[index] + 1
            self.assertEqual(identity_matches(original, changed), index == 1)
        for left, right in [([1, 2, 3], [1, 9, 3]), ((1, 2, 3, 4), (1, 9, 3, 4)),
                            ([1, 2, 3, 4], [1, 9, 3]), (None, [1, 2, 3, 4])]:
            self.assertFalse(identity_matches(left, right))
        self.assertTrue(identity_matches([1, 2, 3], [1, 2, 3]))

    def test_snapshot_evidence_all_fields_and_missing_fields(self):
        original = {'identity': ['/git/dir', 1, 2, 3], 'branch': 'main', 'head': 'abc',
                    'files': 'filehash', 'flags': 'flags', 'index': 'index', 'status': ''}
        changed = copy.deepcopy(original)
        changed['identity'][1] += 1
        self.assertTrue(snapshots_match(original, changed))
        self.assertTrue(fields_match(original, changed, ('identity', 'branch', 'files', 'flags')))
        for field in ('branch', 'head', 'files', 'flags', 'index', 'status'):
            other = copy.deepcopy(changed)
            other[field] += 'x'
            self.assertFalse(snapshots_match(original, other), field)
        for index in (0, 2, 3):
            other = copy.deepcopy(changed)
            other['identity'][index] = 'changed'
            self.assertFalse(snapshots_match(original, other), index)
        del changed['flags']
        self.assertFalse(snapshots_match(original, changed))
        self.assertFalse(fields_match(original, changed, ('identity', 'flags')))

    def test_audit_identity_uses_its_own_device_position(self):
        identity = [1, 2, 3, 4, 5, 6]
        for index in range(6):
            changed = identity.copy()
            changed[index] += 1
            self.assertEqual(audit_identity_matches(identity, changed), index == 0)
        self.assertFalse(audit_identity_matches([1, 2], [9, 2]))
