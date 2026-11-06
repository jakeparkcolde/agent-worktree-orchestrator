import json
import tempfile
import time
import unittest
from pathlib import Path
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

    def test_codex_hook_disabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'abc.json').write_text(json.dumps({'percent':85,'updated':time.time(),'agent':'codex'}))
            self.assertIsNone(prompt({'session_id':'abc'}, 'codex', root))
            self.assertFalse((root / 'abc.notices.json').exists())


class HookProcessTest(unittest.TestCase):
    def run_hook(self, script, payload, home, *args):
        import os, subprocess, sys
        path = Path(__file__).parent / script
        return subprocess.run([sys.executable, str(path), *args], input=payload, text=True,
                              capture_output=True, timeout=3, env={**os.environ, 'HOME':str(home)})

    def test_non_dict_stdin_and_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / '.cache/context-watch'; root.mkdir(parents=True)
            for raw in ('null', '[]', '42'):
                for script, args in (('claude_capture.py', ()), ('prompt_hook.py', ('claude-code',))):
                    r = self.run_hook(script, raw, tmp, *args)
                    self.assertEqual((r.returncode, r.stdout, r.stderr), (0, '', ''))
                (root / 'abc.json').write_text(raw)
                r = self.run_hook('prompt_hook.py', '{"session_id":"abc"}', tmp, 'claude-code')
                self.assertEqual((r.returncode, r.stdout, r.stderr), (0, '', ''))
            (root / 'abc.json').write_text(json.dumps({'percent':90,'updated':time.time(),'agent':'claude-code'}))
            for raw in ('null', '[]', '42'):
                (root / 'abc.notices.json').write_text(raw)
                r = self.run_hook('prompt_hook.py', '{"session_id":"abc"}', tmp, 'claude-code')
                self.assertEqual((r.returncode, r.stdout, r.stderr), (0, '', ''))

    def test_lock_contention_skips_without_waiting(self):
        import fcntl
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / '.cache/context-watch'; root.mkdir(parents=True)
            (root / 'abc.json').write_text(json.dumps({'percent':90,'updated':time.time(),'agent':'claude-code'}))
            with (root / 'abc.lock').open('a') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                r = self.run_hook('prompt_hook.py', '{"session_id":"abc"}', tmp, 'claude-code')
                self.assertEqual((r.returncode, r.stdout, r.stderr), (0, '', ''))
                self.assertFalse((root / 'abc.notices.json').exists())

if __name__ == '__main__':
    unittest.main()
