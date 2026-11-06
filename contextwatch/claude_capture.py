"""Capture the statusline's explicit Claude context percentage by session."""
import json
import os
from pathlib import Path
import re
import sys
import time

def capture(data, root):
    if not isinstance(data, dict) or os.getpid() <= 0:
        return False
    sid = data.get('session_id')
    window = data.get('context_window')
    if not isinstance(window, dict):
        return False
    remaining = window.get('remaining_percentage')
    if not isinstance(sid, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', sid) or isinstance(remaining, bool) or not isinstance(remaining, (int, float)) or not 0 <= remaining <= 100:
        return False
    root.mkdir(parents=True, exist_ok=True)
    dest = root / (sid + '.json')
    temp = root / f'.{sid}.{os.getpid()}.tmp'
    temp.write_text(json.dumps({'session_id': sid, 'percent': round(100 - remaining), 'updated': time.time(), 'agent': 'claude-code'}))
    os.replace(temp, dest)
    return True

if __name__ == '__main__':
    try:
        capture(json.load(sys.stdin), Path.home() / '.cache/context-watch')
    except Exception:
        pass
