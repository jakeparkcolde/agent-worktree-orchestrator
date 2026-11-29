#!/usr/bin/env python3
"""Dynamic lead role resolution and Herdr pane safety checks; stdlib only."""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any

DEFAULT_ACTIVE_JSON = (
    Path.home()
    / 'orca/projects/Studio_base/handoffs/work/2026-11-21-neon-leads/active.json'
)

# Canonical role key -> primary key in active.json
ROLE_TO_ACTIVE_KEY: dict[str, str] = {
    'overall-lead': 't55k',
    'worktree-lead': 't550',
    'dev-lead': 't54z',
    'marketing-lead': 't54r',
    'agentnote-lead': 't54v',
    'agentdeck-lead': 't54s',
    'dist-lead': 't54w',
    'dist-ops-lead': 't55r',
    'sales-lead': 't54t',
    'sales-ops-lead': 't55n',
    'tide-lead': 't55v',
    'sns-ops-lead': 't55w',
    'content-lead': 't561',
    'gitbap-lead': 't563',
    'yellowrank-lead': 't564',
    'hakik-lead': 't565',
    'mini-rewrite-lead': 't569',
    'agentchat-lead': 't560',
    'smart-glasses-lead': 't54x',
    'g2-community-lead': 't57z',
    'clock-lead': 't59k',
    'security-lead': 't54y',
    'lecture-lead': 't55t',
    'adhoc-lead': 't55s',
    'course-deck-lead': 't55z',
    'devbasics-lead': 't562',
    'nyangkyo-lead': 't55x',
    'meta-ads-lead': 't55y',
    'ar-reviewers-lead': 't55p',
    'goyangachi-lead': 't55q',
    'ikko-lead': 't57m',
    'ilson-box-lead': 't55m',
    'macmini-ops-lead': 'macmini/t3y',
    'colde-site-lead': 't56q',
    'hardware-lead': 't5gq',
    'jarvis-lead': 't582',
    'agent-family-lead': 't5jy',
    'agent-community-lead': 't5n1',
    'agent-call-lead': 't5k7',
    'wiki-lead': 't5k3',
    'stackchan-lead': 't5kb',
}

ACTIVE_KEY_TO_ROLE: dict[str, str] = {
    active_key: role for role, active_key in ROLE_TO_ACTIVE_KEY.items()
}

ROLE_LABELS: dict[str, str] = {
    'overall-lead': '전체 총괄',
    'worktree-lead': '작업폴더 관리 총괄',
    'dev-lead': '개발 프로젝트 총괄',
    'marketing-lead': '마케팅 총괄',
    'agentnote-lead': 'agentnote 총괄',
    'agentdeck-lead': 'agentdeck 총괄',
    'dist-lead': '유통 총괄',
    'dist-ops-lead': '유통 실무 총괄',
    'sales-lead': '판매 총괄',
    'sales-ops-lead': '판매 실무 총괄',
    'tide-lead': 'tide.pub 리뉴얼 총괄',
    'sns-ops-lead': 'SNS 운영 총괄',
    'content-lead': '콘텐츠 스튜디오 총괄',
    'gitbap-lead': '깃밥 프로젝트 총괄',
    'yellowrank-lead': '옐로랭크 총괄',
    'hakik-lead': '학익 프로젝트 총괄',
    'mini-rewrite-lead': '맥미니 운영 재작성 총괄',
    'agentchat-lead': 'agentchat 총괄 (카카오톡 브릿지)',
    'smart-glasses-lead': '스마트 글래스 총괄',
    'g2-community-lead': '스마트 글래스 스튜디오 / G2 커뮤니티',
    'clock-lead': 'Clock Studio',
    'security-lead': '보안점검 총괄',
    'lecture-lead': '강의 스튜디오 총괄',
    'adhoc-lead': '단발성 업무 총괄',
    'course-deck-lead': '강의 자료 총괄',
    'devbasics-lead': '개발 기초 총괄',
    'nyangkyo-lead': '냥교 총괄',
    'meta-ads-lead': '메타 광고 관리',
    'ar-reviewers-lead': 'AR 체험단 총괄',
    'goyangachi-lead': '고양아치네 4차 공구 총괄',
    'ikko-lead': 'IKKO 개발 총괄',
    'ilson-box-lead': '일손 Box 대화',
    'macmini-ops-lead': '맥미니 자동화 운영 총괄',
    'colde-site-lead': 'colde.kr 홈페이지 총괄',
    'hardware-lead': '하드웨어 개발 총괄',
    'jarvis-lead': '자비스 총괄',
    'agent-family-lead': 'Agent. 총괄',
    'agent-community-lead': 'Agent.Community 총괄',
    'agent-call-lead': 'Agent.Call 총괄 (KAT)',
    'wiki-lead': 'LLM 위키 총괄',
    'stackchan-lead': '스택찬 총괄',
}

# Legacy and historical terminal IDs mapped to canonical role keys
LEGACY_TO_ROLE: dict[str, str] = {
    't2py': 'overall-lead',
    't55k': 'overall-lead',
    't5bg': 'overall-lead',
    't2q6': 'worktree-lead',
    't550': 'worktree-lead',
    't54z': 'dev-lead',
    't2q8': 'marketing-lead',
    't54r': 'marketing-lead',
    't54v': 'agentnote-lead',
    't54s': 'agentdeck-lead',
    't54w': 'dist-lead',
    't2tk': 'dist-ops-lead',
    't55r': 'dist-ops-lead',
    't54t': 'sales-lead',
    't2qd': 'sales-ops-lead',
    't55n': 'sales-ops-lead',
    't4c2': 'tide-lead',
    't55v': 'tide-lead',
    't2rn': 'sns-ops-lead',
    't55w': 'sns-ops-lead',
    't2q3': 'content-lead',
    't561': 'content-lead',
    't2q1': 'gitbap-lead',
    't563': 'gitbap-lead',
    't2q5': 'yellowrank-lead',
    't564': 'yellowrank-lead',
    't2pq': 'hakik-lead',
    't565': 'hakik-lead',
    't2q2': 'mini-rewrite-lead',
    't2vd': 'mini-rewrite-lead',
    't569': 'mini-rewrite-lead',
    't560': 'agentchat-lead',
    't5cw': 'agentchat-lead',
    't54x': 'smart-glasses-lead',
    't57z': 'g2-community-lead',
    't59k': 'clock-lead',
    't54y': 'security-lead',
    't2v5': 'lecture-lead',
    't55t': 'lecture-lead',
    't2qg': 'adhoc-lead',
    't55s': 'adhoc-lead',
    't55z': 'course-deck-lead',
    't562': 'devbasics-lead',
    't55x': 'nyangkyo-lead',
    't55y': 'meta-ads-lead',
    't55p': 'ar-reviewers-lead',
    't55q': 'goyangachi-lead',
    't57m': 'ikko-lead',
    't55m': 'ilson-box-lead',
    'macmini/t3y': 'macmini-ops-lead',
    't56q': 'colde-site-lead',
    't5gq': 'hardware-lead',
    't582': 'jarvis-lead',
    't5jy': 'agent-family-lead',
    't5n1': 'agent-community-lead',
    't5k7': 'agent-call-lead',
    't5k3': 'wiki-lead',
    't5kb': 'stackchan-lead',
}

ANSI_ESCAPE_RE = re.compile(r'\x1b(?:\[[0-9;?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))')
PROMPT_LINE_RE = re.compile(r'^\s*[>❯›](.*)$')


def _cmd_prefix(bin_spec: Any) -> list[str]:
    if isinstance(bin_spec, (list, tuple)):
        return [str(x) for x in bin_spec]
    return [str(bin_spec)]


def _run_cmd(argv: list[str], timeout: int = 15) -> tuple[int, bytes, str]:
    try:
        p = subprocess.run(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
        )
        return p.returncode, p.stdout, p.stderr.decode('utf-8', 'replace').strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return 125, b'', str(e)


def load_active_leads(active_path: Path | str = DEFAULT_ACTIVE_JSON) -> dict[str, dict[str, Any]]:
    """Load active.json lead registry; returns empty dict on error."""
    path = Path(active_path)
    try:
        raw = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    return {
        str(k): v
        for k, v in raw.items()
        if isinstance(v, dict)
    }


def _extract_address(entry: dict[str, Any]) -> str | None:
    addr = entry.get('address')
    if isinstance(addr, str) and addr.strip():
        return addr.strip()
    return None


def _extract_label(entry: dict[str, Any], role: str | None) -> str | None:
    label = entry.get('role')
    if isinstance(label, str) and label.strip():
        return label.strip()
    if role:
        return ROLE_LABELS.get(role)
    return None


def resolve_owner(
    owner_or_role: str | None,
    active_path: Path | str = DEFAULT_ACTIVE_JSON,
) -> dict[str, Any]:
    """Resolve a canonical role key, legacy terminal ID, or active address."""
    if owner_or_role is None or not str(owner_or_role).strip():
        return {
            'raw': owner_or_role,
            'role': None,
            'address': None,
            'label': None,
            'resolved': False,
        }

    token = str(owner_or_role).strip()
    token_lower = token.lower()
    active = load_active_leads(active_path)

    # Determine canonical role if known
    role: str | None = None
    if token_lower in ROLE_TO_ACTIVE_KEY:
        role = token_lower
    elif token in LEGACY_TO_ROLE:
        role = LEGACY_TO_ROLE[token]
    elif token_lower in LEGACY_TO_ROLE:
        role = LEGACY_TO_ROLE[token_lower]

    # 1. Direct key lookup in active.json (exact or lowercased)
    for candidate_key in (token, token_lower):
        if candidate_key in active:
            entry = active[candidate_key]
            addr = _extract_address(entry)
            resolved_role = role or ACTIVE_KEY_TO_ROLE.get(candidate_key)
            if resolved_role is None and '-' in candidate_key:
                resolved_role = candidate_key
            return {
                'raw': owner_or_role,
                'role': resolved_role,
                'address': addr,
                'label': _extract_label(entry, resolved_role),
                'resolved': bool(addr),
            }

    # 2. Canonical role lookup in active.json (direct role key or mapped active key)
    if role:
        mapped_key = ROLE_TO_ACTIVE_KEY.get(role)
        for candidate_key in (role, mapped_key):
            if candidate_key and candidate_key in active:
                entry = active[candidate_key]
                addr = _extract_address(entry)
                return {
                    'raw': owner_or_role,
                    'role': role,
                    'address': addr,
                    'label': _extract_label(entry, role),
                    'resolved': bool(addr),
                }

    # 3. Reverse match by live address or resumed_from in active.json
    for active_key, entry in active.items():
        addr = _extract_address(entry)
        resumed = entry.get('resumed_from')
        if token == addr or (isinstance(resumed, str) and token == resumed.strip()):
            resolved_role = role or ACTIVE_KEY_TO_ROLE.get(active_key)
            return {
                'raw': owner_or_role,
                'role': resolved_role,
                'address': addr,
                'label': _extract_label(entry, resolved_role),
                'resolved': bool(addr),
            }

    # 4. Known canonical/legacy role without live active.json entry
    if role:
        return {
            'raw': owner_or_role,
            'role': role,
            'address': None,
            'label': ROLE_LABELS.get(role),
            'resolved': False,
        }

    return {
        'raw': owner_or_role,
        'role': None,
        'address': None,
        'label': None,
        'resolved': False,
    }


def _hc_is_live(address: str, hc_bin: Any) -> bool:
    prefix = _cmd_prefix(hc_bin)
    code, out, _ = _run_cmd([*prefix, 'get', address, '--json'], timeout=15)
    if code != 0:
        return False
    try:
        info = json.loads(out.decode('utf-8', 'replace'))
    except (ValueError, TypeError):
        return False
    return isinstance(info, dict) and info.get('state') == 'live'


def _resolve_live_overview_pane(hc_bin: Any) -> str | None:
    """Resolve the current live overall-lead pane via Herdr's board.view=overview label."""
    prefix = _cmd_prefix(hc_bin)
    code, out, _ = _run_cmd([*prefix, 'ls', '--json', '--label', 'board.view=overview'], timeout=15)
    if code != 0:
        return None
    try:
        data = json.loads(out.decode('utf-8', 'replace'))
    except (ValueError, TypeError):
        return None
    terminals = data.get('terminals', []) if isinstance(data, dict) else (data if isinstance(data, list) else [])
    for item in terminals:
        if not isinstance(item, dict):
            continue
        if item.get('state') != 'live':
            continue
        labels = item.get('labels')
        if isinstance(labels, dict) and labels and labels.get('board.view') not in (None, 'overview'):
            continue
        addr = item.get('address')
        if isinstance(addr, str) and addr.strip():
            return addr.strip()
    return None


def resolve_overall_lead(
    active_path: Path | str = DEFAULT_ACTIVE_JSON,
    hc_bin: Any = None,
) -> str | None:
    """Resolve the current live address for overall-lead.

    Prefers active.json when live; if hc_bin is provided and the active.json
    address is missing or no longer live (e.g. after handover), falls back to
    the live Herdr pane carrying `board.view=overview`.
    """
    info = resolve_owner('overall-lead', active_path=active_path)
    addr = info['address'] if info.get('resolved') else None
    if hc_bin is not None:
        if addr and _hc_is_live(addr, hc_bin):
            return addr
        live_overview = _resolve_live_overview_pane(hc_bin)
        if live_overview:
            return live_overview
    return addr


def is_pane_safe_to_send(address: str, hc_bin: Any = 'hc') -> tuple[bool, str]:
    """Check whether a Herdr terminal is live, idle/done, and has an empty prompt."""
    if not isinstance(address, str) or not address.strip():
        return False, 'empty address'
    addr = address.strip()
    prefix = _cmd_prefix(hc_bin)

    code, out, err = _run_cmd([*prefix, 'get', addr, '--json'], timeout=15)
    if code != 0:
        return False, f'hc get failed (exit {code}): {err or "unavailable"}'
    try:
        info = json.loads(out.decode('utf-8', 'replace'))
    except (ValueError, TypeError):
        return False, 'hc get returned invalid json'
    if not isinstance(info, dict):
        return False, 'hc get returned non-object'

    state = info.get('state')
    if state != 'live':
        return False, f'terminal state is {state!r}'

    status = info.get('status')
    if isinstance(status, dict):
        status_state = status.get('state')
    elif isinstance(status, str):
        status_state = status
    else:
        status_state = None

    if status_state not in ('idle', 'done'):
        return False, f'terminal status is {status_state!r}'

    code, read_out, read_err = _run_cmd([*prefix, 'read', addr], timeout=15)
    if code != 0:
        return False, f'hc read failed (exit {code}): {read_err or "unavailable"}'

    text = ANSI_ESCAPE_RE.sub('', read_out.decode('utf-8', 'replace'))
    lines = text.splitlines()
    tail = lines[-10:] if lines else []

    prompt_match = None
    for line in reversed(tail):
        m = PROMPT_LINE_RE.match(line)
        if m:
            prompt_match = m
            break

    if prompt_match is None:
        return False, 'no empty prompt line in last 10 lines'

    remainder = prompt_match.group(1).strip()
    if remainder:
        return False, 'unsent draft detected in prompt'

    return True, 'safe'
