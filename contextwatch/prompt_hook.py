"""Add a one-time context reminder at prompt submission; no terminal input."""
import datetime as dt
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

ROOT = Path.home() / '.cache/context-watch'

def is_descendant_of(pid):
    """Do not bind a daemon's inherited terminal to an unrelated session."""
    current = os.getppid()
    for _ in range(32):
        if current == pid:
            return True
        if current <= 1:
            return False
        try:
            out = subprocess.run(['/bin/ps', '-o', 'ppid=', '-p', str(current)], capture_output=True, text=True, timeout=2, check=True).stdout
            current = int(out.strip())
        except (OSError, ValueError, subprocess.SubprocessError):
            return False
    return False

def prompt(data, agent, root=ROOT):
    sid = data.get('session_id')
    if not isinstance(sid, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', sid):
        return None
    root.mkdir(parents=True, exist_ok=True)
    if agent == 'codex' and re.fullmatch(r't[0-9a-z]+', os.environ.get('HC_TERMINAL_ID', '')):
        address = os.environ['HC_TERMINAL_ID']
        try:
            info = json.loads(subprocess.run(['/Users/koldeumaegmini/.local/bin/hc', 'get', address], text=True, capture_output=True, timeout=3, check=True).stdout)
            if not is_descendant_of((info.get('foreground') or {}).get('pid')):
                raise ValueError('terminal ownership unverifiable')
            bindings = root / 'bindings'; bindings.mkdir(exist_ok=True)
            temp = bindings / f'.{address}.{os.getpid()}.tmp'
            temp.write_text(json.dumps({'session_id': sid, 'created_ms': info['created_ms']})); os.replace(temp, bindings / (address + '.json'))
        except (OSError, ValueError, KeyError, subprocess.SubprocessError):
            pass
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
    if agent == 'claude-code':
        return f'컨텍스트 {pct}%: 상태를 기록하고 다음 안전한 시점에 /compact 하세요.' if pct < 90 else f'컨텍스트 {pct}%: 작은 단계만 마치고 상태 기록 후 즉시 /compact 하세요.'
    return f'컨텍스트 {pct}%: 상태를 기록하고 총괄에게 전달하여 새 작업자로 정리하세요.'

if __name__ == '__main__':
    try:
        message = prompt(json.load(sys.stdin), sys.argv[1])
        if message:
            print(json.dumps({'hookSpecificOutput': {'hookEventName': 'UserPromptSubmit', 'additionalContext': message}}, ensure_ascii=False))
    except (OSError, ValueError, IndexError, TypeError):
        pass
