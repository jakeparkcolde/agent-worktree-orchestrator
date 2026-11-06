#!/usr/bin/env python3
"""Read visible Herdr status lines and optionally notify at context thresholds."""
import argparse
import fcntl
import hashlib
import datetime as dt
import json
import os
from pathlib import Path
import re
import subprocess
import sys

HC = os.environ.get('CONTEXT_WATCH_HC', '/Users/koldeumaegmini/.local/bin/hc')
STATE = Path.home() / '.local/state/context-watch/state.json'
PATTERNS = {
    'claude-code': re.compile(r'\bCW:\s*[^\n%]*?\b(100|[0-9]{1,2})\s*%', re.I),
    'codex': re.compile(r'\bContext\s+(100|[0-9]{1,2})\s*%\s+used\b', re.I),
}

def parse_context(screen, agent):
    pattern = PATTERNS.get(agent)
    if not pattern:
        return None
    # A statusline is at the bottom of the visible screen. Do not parse history.
    found = list(pattern.finditer(screen))
    return int(found[-1].group(1)) if found else None

def call(*args):
    return subprocess.run([HC, *args], text=True, capture_output=True, timeout=15, check=True).stdout

def get(address):
    return json.loads(call('get', address))

def session_id(info, agent):
    """Identify the actual local conversation, never guess from terminal identity."""
    if '/' in info.get('address', ''):
        return None
    pid = (info.get('foreground') or {}).get('pid')
    if not isinstance(pid, int) or pid <= 0:
        return None
    if agent == 'claude-code':
        try:
            data = json.loads((Path.home() / '.claude' / 'sessions' / f'{pid}.json').read_text())
            value = data.get('sessionId')
            return f'claude:{value}' if isinstance(value, str) and value else None
        except (OSError, ValueError):
            return None
    if agent == 'codex':
        try:
            child = subprocess.run(['pgrep', '-P', str(pid)], capture_output=True, text=True, timeout=5)
            pids = [pid] + [int(p) for p in child.stdout.split()]
            paths = set()
            for process in pids:
                result = subprocess.run(['lsof', '-p', str(process), '-Fn'], capture_output=True, text=True, timeout=10)
                paths.update(line[1:] for line in result.stdout.splitlines()
                             if line.startswith('n') and '/.codex/sessions/' in line and line.endswith('.jsonl'))
            return 'codex:' + paths.pop() if len(paths) == 1 else None
        except (OSError, ValueError, subprocess.SubprocessError):
            return None
    return None

def notification_key(session, date, threshold):
    digest = hashlib.sha256(session.encode('utf-8')).hexdigest()
    return f'{digest}:{date}:{threshold}'

def safe_send(address, message):
    info = get(address)
    if info.get('state') != 'live' or (info.get('status') or {}).get('state') not in ('idle', 'working', 'done'):
        return False
    # hc independently refuses blocked dialogs; do not force or retry.
    call('send', address, message)
    return True

def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--dry-run', action='store_true', help='inspect only (default)')
    ap.add_argument('--apply', action='store_true', help='send notifications and persist state')
    args = ap.parse_args()
    if args.dry_run and args.apply:
        ap.error('choose either --dry-run or --apply')
    today = dt.datetime.now().astimezone().date().isoformat()
    state = {}
    if args.apply and STATE.exists():
        try:
            state = json.loads(STATE.read_text())
        except (OSError, ValueError):
            print('State unreadable; refusing to send', file=sys.stderr)
            return 1
    listing = json.loads(call('ls', '--json'))['terminals']
    hits, notes = [], []
    for t in listing:
        if t.get('state') != 'live' or t.get('agent') not in PATTERNS:
            continue
        address = t['address']
        try:
            info = get(address)
            screen = call('read', '--lines', '0', address)
            pct = parse_context(screen, t['agent'])
            if pct is None or pct < 80:
                continue
            hits.append({'address': address, 'agent': t['agent'], 'percent': pct, 'status': t.get('status'), 'where': t.get('where')})
            level = 90 if pct >= 90 else 80
            session = session_id(info, t['agent'])
            if not session:
                notes.append(f'{address}: session identity unavailable; skipped')
                continue
            key = notification_key(session, today, level)
            if key in state:
                continue
            rule = f'컨텍스트 {pct}%: 80% 이상이면 다음 안전한 지점에 HANDOFF/PROGRESS 기록 후 정리, 90% 이상이면 작은 단계만 마치고 즉시 기록·정리. Codex 작업자는 총괄에게 알리세요.'
            blocked = (info.get('status') or {}).get('state') not in ('idle', 'working', 'done')
            if not args.apply:
                notes.append(f'{address}: blocked or unavailable; would skip' if blocked else f'{address}: would notify at {level}%')
                continue
            if not safe_send(address, rule):
                notes.append(f'{address}: blocked or unavailable; skipped')
                continue
            state[key] = 'sent'
            STATE.parent.mkdir(parents=True, exist_ok=True)
            temp = STATE.with_suffix('.tmp')
            temp.write_text(json.dumps(state, ensure_ascii=False, indent=2))
            os.replace(temp, STATE)
            notes.append(f'{address}: {pct}% notified ({level}%)')
            parent = t.get('parent') or info.get('parent') or (info.get('labels') or {}).get('board.parent')
            if t['agent'] == 'codex' and parent and parent != address:
                try:
                    if not safe_send(parent, f'작업자 {address} 컨텍스트 {pct}%: 상태 기록 및 정리 지시를 보냈습니다.'):
                        notes.append(f'{parent}: parent blocked or unavailable')
                except (subprocess.SubprocessError, ValueError, OSError) as e:
                    notes.append(f'{parent}: parent notification failed: {e}')
            elif t['agent'] == 'codex' and not parent:
                notes.append(f'{address}: owner unknown')
        except (subprocess.SubprocessError, ValueError, OSError) as e:
            notes.append(f'{address}: read/send failed: {e}')
    if args.apply and notes:
        try:
            if not safe_send('t87', '컨텍스트 점검: ' + '; '.join(notes)):
                notes.append('t87: summary blocked or unavailable')
        except (subprocess.SubprocessError, ValueError, OSError) as e:
            notes.append(f't87: summary failed: {e}')
    print(json.dumps({'mode': 'apply' if args.apply else 'dry-run', 'hits': hits, 'notes': notes}, ensure_ascii=False, indent=2))
    return 0

if __name__ == '__main__':
    # Prevent overlapping scheduled runs from sending the same notice twice.
    if '--apply' in sys.argv:
        STATE.parent.mkdir(parents=True, exist_ok=True)
        with (STATE.parent / 'watch.lock').open('a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                sys.exit('context-watch is already running')
            sys.exit(main())
    sys.exit(main())
