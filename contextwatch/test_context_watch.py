import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from context_watch import parse_context
from claude_capture import capture
from prompt_hook import prompt

class ContextTest(unittest.TestCase):
    def test_status_footer(self):
        self.assertEqual(parse_context('한글\nCW: 🔋 █████████░ 90% │ 7D: 46%', 'claude-code'), 90)
        self.assertEqual(parse_context('한글\nContext 3% used · weekly 91%', 'codex'), 3)
        self.assertIsNone(parse_context('CW: 90%\n' + '\n'.join(['대화']*8), 'claude-code'))
        self.assertIsNone(parse_context('weekly 90%', 'codex'))

    def test_capture_and_notice_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertTrue(capture({'session_id':'abc', 'context_window':{'remaining_percentage':19}}, root))
            self.assertIn('/compact', prompt({'session_id':'abc'}, 'claude-code', root))
            self.assertIsNone(prompt({'session_id':'abc'}, 'claude-code', root))
            capture({'session_id':'abc', 'context_window':{'remaining_percentage':9}}, root)
            self.assertIn('즉시', prompt({'session_id':'abc'}, 'claude-code', root))
            self.assertIsNone(prompt({'session_id':'abc'}, 'claude-code', root))

    def test_direct_90_marks_80(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            capture({'session_id':'abc', 'context_window':{'remaining_percentage':5}}, root)
            self.assertIsNotNone(prompt({'session_id':'abc'}, 'claude-code', root))
            capture({'session_id':'abc', 'context_window':{'remaining_percentage':15}}, root)
            self.assertIsNone(prompt({'session_id':'abc'}, 'claude-code', root))

    def test_invalid_or_stale(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertFalse(capture({'session_id':'../x', 'context_window':{'remaining_percentage':1}}, root))
            (root / 'abc.json').write_text(json.dumps({'percent':99,'updated':time.time()-2000,'agent':'claude-code'}))
            self.assertIsNone(prompt({'session_id':'abc'}, 'claude-code', root))

    def test_codex_context_from_session_cache(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict('os.environ', {'HC_TERMINAL_ID':''}):
            root = Path(tmp)
            (root / 'abc.json').write_text(json.dumps({'percent':85,'updated':time.time(),'agent':'codex'}))
            self.assertIn('총괄', prompt({'session_id':'abc'}, 'codex', root))
            self.assertIsNone(prompt({'session_id':'abc'}, 'codex', root))

if __name__ == '__main__':
    unittest.main()
