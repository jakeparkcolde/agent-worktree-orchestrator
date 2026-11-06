"""Add a one-time context reminder at prompt submission; no terminal input."""
import datetime as dt
import fcntl
import json
import os
from pathlib import Path
import re
import sys
import time

ROOT = Path.home() / '.cache/context-watch'

def prompt(data, agent, root=ROOT):
    if agent != 'claude-code':
        return None
    sid = data.get('session_id')
    if not isinstance(sid, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', sid):
        return None
    root.mkdir(parents=True, exist_ok=True)
    try:
        info = json.loads((root / (sid + '.json')).read_text())
        pct, updated = info['percent'], info['updated']
        if info.get('agent') != agent or not isinstance(pct, (int, float)) or not 80 <= pct <= 100 or not 0 <= time.time() - updated <= 1800:
            return None
    except (OSError, ValueError, KeyError, TypeError):
        return None
    with (root / (sid + '.lock')).open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        path = root / (sid + '.notices.json')
        try:
            state = json.loads(path.read_text())
        except FileNotFoundError:
            state = {}
        except (OSError, ValueError):
            return None
        today = dt.datetime.now().astimezone().date().isoformat()
        level = '90' if pct >= 90 else '80'
        if level in state.get(today, []):
            return None
        levels = set(state.get(today, [])); levels.add(level)
        if level == '90': levels.add('80')
        temp = root / f'.{sid}.{os.getpid()}.notices.tmp'
        temp.write_text(json.dumps({today: sorted(levels)})); os.replace(temp, path)
    return f'컨텍스트 {pct}%: 상태를 기록하고 다음 안전한 시점에 /compact 하세요.' if pct < 90 else f'컨텍스트 {pct}%: 작은 단계만 마치고 상태 기록 후 즉시 /compact 하세요.'

if __name__ == '__main__':
    try:
        message = prompt(json.load(sys.stdin), sys.argv[1])
        if message:
            print(json.dumps({'hookSpecificOutput': {'hookEventName': 'UserPromptSubmit', 'additionalContext': message}}, ensure_ascii=False))
    except (OSError, ValueError, IndexError, TypeError):
        pass
