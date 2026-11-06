import unittest
from context_watch import parse_context

class ParseTest(unittest.TestCase):
    def test_claude(self):
        self.assertEqual(parse_context('작업 중\nCW: 🔋 █████████░ 90% │ 7D: 🔋 46%', 'claude-code'), 90)
    def test_codex(self):
        self.assertEqual(parse_context('한글 작업\nRead brief · Context 3% used · weekly 91% left', 'codex'), 3)
    def test_no_fabricated_data(self):
        self.assertIsNone(parse_context('한글 90% weekly 90% left', 'codex'))
        self.assertIsNone(parse_context('Context 90% used', 'antigravity'))
    def test_latest(self):
        self.assertEqual(parse_context('CW: 40%\nCW: 100%', 'claude-code'), 100)

class SessionTest(unittest.TestCase):
    def test_keys_follow_sessions_not_terminal(self):
        from context_watch import notification_key
        self.assertEqual(notification_key('claude:session-a', '2026-11-06', 80), notification_key('claude:session-a', '2026-11-06', 80))
        self.assertNotEqual(notification_key('claude:session-a', '2026-11-06', 80), notification_key('claude:session-b', '2026-11-06', 80))
        self.assertNotEqual(notification_key('claude:session-a', '2026-11-06', 80), notification_key('claude:session-a', '2026-11-06', 90))

    def test_claude_session_and_missing(self):
        from unittest.mock import patch
        from context_watch import session_id
        with patch('pathlib.Path.read_text', return_value='{"sessionId":"abc"}'):
            self.assertEqual(session_id({'address':'t1', 'foreground':{'pid':123}}, 'claude-code'), 'claude:abc')
            self.assertIsNone(session_id({'address':'macmini/t1', 'foreground':{'pid':123}}, 'claude-code'))
        self.assertIsNone(session_id({'address':'t1'}, 'claude-code'))

    def test_codex_unique_open_rollout(self):
        from unittest.mock import patch
        from types import SimpleNamespace
        from context_watch import session_id
        outputs = [SimpleNamespace(stdout='456\n'), SimpleNamespace(stdout='n/Users/a/.codex/sessions/2026/a.jsonl\n'), SimpleNamespace(stdout='')]
        with patch('context_watch.subprocess.run', side_effect=outputs):
            self.assertEqual(session_id({'address':'t1', 'foreground':{'pid':123}}, 'codex'), 'codex:/Users/a/.codex/sessions/2026/a.jsonl')

if __name__ == '__main__':
    unittest.main()
