"""Capture the statusline's explicit Claude context percentage by session."""
import json
import os
from pathlib import Path
import re
import sys
import time

def capture(data, root):
    sid = data.get('session_id')
    remaining = (data.get('context_window') or {}).get('remaining_percentage')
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
    except (ValueError, OSError, TypeError):
        pass
