#!/usr/bin/env python3
"""Inspect Herdr context usage and update the lead's memo; never send input."""
import argparse
import datetime as dt
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

HOME = Path.home()
HC = '/Users/koldeumaegmini/.local/bin/hc'
CACHE = HOME / '.cache/context-watch'
MEMO = HOME / 'orca/projects/Studio_base/dashboard/status/context.md'
PATTERNS = {'claude-code': re.compile(r'\bCW:\s*[^\n%]*?\b(100|[0-9]{1,2})\s*%', re.I),
            'codex': re.compile(r'\bContext\s+(100|[0-9]{1,2})\s*%\s+used\b', re.I)}

def parse_context(screen, agent):
    pattern = PATTERNS.get(agent)
    if not pattern:
        return None
    # Only the visible screen's bottom status area; exclude conversation content.
    lines = screen.rstrip().splitlines()[-6:]
    found = list(pattern.finditer('\n'.join(lines)))
    return int(found[-1].group(1)) if found else None

def call(*args):
    return subprocess.run([HC, *args], text=True, capture_output=True, timeout=15, check=True).stdout

def atomic_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f'.{path.name}.{os.getpid()}.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False))
    os.replace(tmp, path)

def safe_id(s):
    return isinstance(s, str) and bool(re.fullmatch(r'[A-Za-z0-9_-]{1,128}', s))

def session_id(info, agent):
    if '/' in info.get('address', ''):
        return None
    pid = (info.get('foreground') or {}).get('pid')
    if not isinstance(pid, int) or pid <= 0:
        return None
    if agent == 'claude-code':
        try:
            value = json.loads((HOME / '.claude/sessions' / f'{pid}.json').read_text()).get('sessionId')
            return value if safe_id(value) else None
        except (OSError, ValueError):
            return None
    if agent == 'codex':
        # Hook supplies session_id and the live terminal identity. Binding includes
        # terminal creation time to avoid attributing a recycled terminal address.
        try:
            data = json.loads((CACHE / 'bindings' / (info['address'] + '.json')).read_text())
            sid = data.get('session_id')
            if data.get('created_ms') == info.get('created_ms') and safe_id(sid):
                return sid
        except (OSError, ValueError, KeyError):
            pass
    return None

def scan(write_cache=False):
    hits, errors = [], []
    listing = json.loads(call('ls', '--json'))['terminals']
    for t in listing:
        if t.get('state') != 'live' or t.get('agent') not in PATTERNS:
            continue
        address = t['address']
        try:
            info = json.loads(call('get', address))
            pct = parse_context(call('read', '--lines', '0', address), t['agent'])
            if pct is None:
                continue
            sid = session_id(info, t['agent'])
            if write_cache and t['agent'] == 'codex' and sid:
                atomic_json(CACHE / (sid + '.json'), {'session_id': sid, 'percent': pct, 'updated': time.time(), 'agent': 'codex'})
            if pct >= 80:
                hits.append({'address': address, 'agent': t['agent'], 'percent': pct, 'where': t.get('where', ''), 'parent': t.get('parent') or info.get('parent') or (info.get('labels') or {}).get('board.parent'), 'session_known': bool(sid)})
        except (subprocess.SubprocessError, ValueError, OSError) as e:
            errors.append(f'{address}: {type(e).__name__}')
    return hits, errors

def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--dry-run', action='store_true')
    ap.add_argument('--apply', action='store_true')
    args = ap.parse_args()
    if args.dry_run and args.apply:
        ap.error('choose --dry-run or --apply')
    hits, errors = scan(write_cache=args.apply)
    if args.apply:
        lines = ['# 컨텍스트 현황', '', '## 총괄 할 일', '']
        for hit in hits:
            owner = f" · 담당 총괄 {hit['parent']}" if hit['parent'] else ' · 담당 총괄 미확인'
            lines.append(f"- {hit['address']} · {hit['agent']} {hit['percent']}% · {hit['where']}{owner}")
        if not hits:
            lines.append('- 80% 이상 확인된 세션 없음')
        if errors:
            lines.extend(['', '## 읽기 실패', ''] + ['- ' + e for e in errors])
        lines.extend(['', '기록 후 정리: 80% 다음 안전한 지점, 90% 작은 단계 후 즉시.', ''])
        MEMO.parent.mkdir(parents=True, exist_ok=True)
        tmp = MEMO.with_name(f'.{MEMO.name}.{os.getpid()}.tmp')
        tmp.write_text('\n'.join(lines)); os.replace(tmp, MEMO)
    print(json.dumps({'mode': 'apply' if args.apply else 'dry-run', 'hits': hits, 'errors': errors}, ensure_ascii=False, indent=2))
    return 0

if __name__ == '__main__':
    sys.exit(main())
