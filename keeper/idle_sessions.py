#!/usr/bin/env python3
"""Safely close finished, idle local agent sessions with resume ledger; stdlib only."""
from __future__ import annotations

import collections
import datetime as dt
import hashlib
import importlib.util
import json
import math
import os
import re
import shlex
import signal
import sys
import time
from pathlib import Path
from typing import Any, Callable


def _load_sibling(name: str):
    if __package__:
        mod = __import__(f'{__package__}.{name}', fromlist=[name])
        if name != 'keeper' or hasattr(mod, 'git'):
            return mod
    existing = sys.modules.get(name)
    if existing is not None and (name != 'keeper' or hasattr(existing, 'git')):
        return existing
    pkg_existing = sys.modules.get(f'keeper.{name}')
    if pkg_existing is not None and (name != 'keeper' or hasattr(pkg_existing, 'git')):
        return pkg_existing
    path = Path(__file__).resolve().parent / f'{name}.py'
    mod_name = f'keeper.{name}' if name in sys.modules else name
    spec = importlib.util.spec_from_file_location(mod_name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


k = _load_sibling('keeper')
roles = _load_sibling('roles')

KST = dt.timezone(dt.timedelta(hours=9))
GIB = 1024.0 ** 3

AGENT_APPS = frozenset({'antigravity', 'claude-code', 'codex'})
SHELL_BASENAMES = frozenset({'zsh', 'bash', 'sh', '-zsh', '-bash'})
DEFAULT_IDLE_HOURS = 6.0
DEFAULT_SIGTERM_TIMEOUT = 5.0
DEFAULT_SIGTERM_POLL = 0.2
DEFAULT_SETTLE_SECONDS = 2.0
SELF_PROTECTED_TERMINAL = 't550'
PERSONAL_DESK_SPACE_ID = 'sp8a05ed3406ca2a455b95fa559213f7b7'

DEFAULT_ROLES_JSON = (
    Path.home() / 'orca/projects/Studio_base/tools/orchestration/roles.json'
)
DEFAULT_AGENTS_MD = (
    Path.home() / 'orca/projects/Studio_base/AGENTS.md'
)
DEFAULT_VIEW_JSON = (
    Path.home() / '.config/herdr-app/view.json'
)
DEFAULT_INBOX_LOG = (
    Path.home() / 'orca/projects/Studio_base/dashboard/inbox-log.md'
)
DEFAULT_VOICE_TARGETS_REL = Path('.local/share/jarvis-voice/targets.json')
DEFAULT_VOICE_ENABLED_REL = Path('.local/share/jarvis-voice/enabled')

ACTIVITY_STATE_FILENAME = 'idle-session-activity.json'
LEDGER_FILENAME = 'idle-closed-sessions.md'
LATEST_REPORT_FILENAME = 'idle-close-latest.json'

ANSI_ESCAPE_RE = re.compile(
    r'\x1b(?:\[[0-9;?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))'
)
PROMPT_LINE_RE = re.compile(r'^\s*[>❯›](.*)$')
AGY_EMPTY_PROMPT_PLACEHOLDERS = frozenset({
    'Auto mode: edits & safe commands auto-approved (shift+tab to cycle)',
    'Plan mode: read-only, will propose a plan before editing (shift+tab to cycle)',
    'Review mode: confirm edits and commands (shift+tab to cycle)',
    'Ask before edits (shift+tab to cycle)',
})
SCREEN_FOOTER_RE = re.compile(
    r'^\[hc\]\s+incomplete:'
    r'|^\s*📌.*(?:│|⚡\s*\d+%|CW:)'
    r'|^\s*📁.*│.*(?:🔀|📊)'
    r'|^\s*(?:←\s*for agents\s*·\s*)?\?\s*for shortcuts\b'
    r'|^\s*⏵+'
    r'|^\s*[─━═\-]{10,}$'
)
CODEX_USAGE_RE = re.compile(r'\b(?:(?:weekly|5h)\s+\d+%\s+left|Context\s+\d+%\s+used)\b')
UUID_RE = re.compile(
    r'[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}'
)
TERMINAL_ADDR_RE = re.compile(
    r'(?:(?<![A-Za-z0-9_.-])[A-Za-z0-9_.-]+/)?\bt[0-9a-z]+\b'
)

OPEN_PROMPT_PATTERNS = tuple(
    re.compile(pat, flags)
    for pat, flags in (
        (r'Allow once', re.IGNORECASE),
        (r'Allow always', re.IGNORECASE),
        (r'Do you want to proceed', re.IGNORECASE),
        (r'Trust this folder', re.IGNORECASE),
        (r'Enter to select', re.IGNORECASE),
        (r'Space to select', re.IGNORECASE),
        (r'Esc to cancel', re.IGNORECASE),
        (r'Yes,\s*allow', re.IGNORECASE),
        (r'\bApprove\b', re.IGNORECASE),
        (r'\bDeny\b', re.IGNORECASE),
        (r'\[Y/n\]', 0),
        (r'\[y/N\]', 0),
        (r'\(y/n\)', re.IGNORECASE),
        (r'Waiting for user', re.IGNORECASE),
        (r'permission required', re.IGNORECASE),
        (r'Choose an option', re.IGNORECASE),
        (r'\bask_question\b', re.IGNORECASE),
    )
)

MCP_IGNORE_SUBSTRINGS = (
    'agentnote/server/mcp/',
    'mcp-server',
    '@modelcontextprotocol/',
    'mcp_server',
    'mcp.py',
)

LEDGER_HEADER = (
    '# 유휴 에이전트 자동 정리 장부\n\n'
    '| 종료 시각(KST) | 창 | 에이전트 | 라벨/위치 | 탭 | cwd | 재개 ID | 종료 방식 | 재개 명령 |\n'
    '|---|---|---|---|---|---|---|---|---|\n'
)


def _now_ts(now: float | int | dt.datetime | None) -> float:
    if now is None:
        return time.time()
    if isinstance(now, dt.datetime):
        if now.tzinfo is None:
            return now.replace(tzinfo=KST).timestamp()
        return now.timestamp()
    return float(now)


def _format_kst_timestamp(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, tz=KST).strftime('%Y-%m-%d %H:%M KST')


def _validate_hours(value: Any, source: str = 'hours') -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f'invalid {source}: must be a positive finite number')
    result = float(value)
    if not math.isfinite(result) or result <= 0.0:
        raise ValueError(f'invalid {source}: must be > 0 and finite')
    return result


def resolve_threshold_hours(hours: Any, state_dir: Path) -> float:
    """Resolve and validate idle threshold hours from CLI arg or config.json."""
    if hours is not None:
        return _validate_hours(hours, 'hours')
    config_path = state_dir / 'config.json'
    if config_path.exists():
        try:
            cfg = json.loads(config_path.read_text(encoding='utf-8'))
        except (OSError, ValueError) as e:
            raise ValueError(f'invalid keeper config: {e}') from e
        if not isinstance(cfg, dict):
            raise ValueError('keeper config must be a JSON object')
        if 'idle_close_hours' in cfg:
            return _validate_hours(cfg['idle_close_hours'], 'idle_close_hours')
    return DEFAULT_IDLE_HOURS


def _run_cmd(argv: list[str], timeout: int = 20) -> tuple[int, bytes, str]:
    return roles._run_cmd(argv, timeout=timeout)


def _default_pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def load_lead_terminals_from_roles_json(roles_json_path: Path | str) -> set[str]:
    """Load protected lead terminal IDs from Studio_base roles.json (fail-closed)."""
    path = Path(roles_json_path)
    try:
        raw = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as e:
        raise RuntimeError(f'failed to parse roles.json ({path}): {e}') from e
    if not isinstance(raw, dict) or not isinstance(raw.get('roles'), list):
        raise RuntimeError(f'malformed roles.json ({path}): missing roles list')
    leads: set[str] = set()
    for entry in raw['roles']:
        if not isinstance(entry, dict):
            raise RuntimeError(f'malformed roles.json ({path}): role entry is not an object')
        term = entry.get('terminal')
        if isinstance(term, str) and term.strip():
            leads.add(term.strip())
    if not leads:
        raise RuntimeError(f'roles.json ({path}) contained zero lead terminals')
    return leads


def _strip_parentheticals(text: str) -> str:
    """Remove parenthesized annotations such as '(+ 탭 t618~t61h)' or '(Claude Fable 5.2)'."""
    prev = text
    while True:
        cleaned = re.sub(r'\([^()]*\)', ' ', prev)
        if cleaned == prev:
            break
        prev = cleaned
    # If an unclosed '(' remains, drop everything from it onward
    idx = prev.find('(')
    if idx != -1:
        prev = prev[:idx]
    return prev


def load_lead_terminals_from_agents_md(agents_md_path: Path | str) -> set[str]:
    """Load protected lead terminal IDs from Studio_base AGENTS.md '## 현재 총괄' table (fail-closed)."""
    path = Path(agents_md_path)
    try:
        text = path.read_text(encoding='utf-8')
    except OSError as e:
        raise RuntimeError(f'failed to read AGENTS.md ({path}): {e}') from e

    lines = text.splitlines()
    section_start: int | None = None
    for idx, line in enumerate(lines):
        if re.match(r'^##\s+현재\s+총괄\b', line.strip()):
            section_start = idx + 1
            break
    if section_start is None:
        raise RuntimeError(f'missing "## 현재 총괄" section in AGENTS.md ({path})')

    leads: set[str] = set()
    table_rows = 0
    for line in lines[section_start:]:
        stripped = line.strip()
        if re.match(r'^##\s+', stripped):
            break
        if not stripped.startswith('|'):
            continue
        cells = [c.strip() for c in stripped.strip('|').split('|')]
        if len(cells) < 3:
            continue
        col3 = cells[2]
        # Skip header row and markdown separator row
        if col3 == '창' or re.fullmatch(r'[\s:-]+', col3):
            continue
        table_rows += 1
        cleaned = _strip_parentheticals(col3).replace('`', ' ')
        for match in TERMINAL_ADDR_RE.findall(cleaned):
            leads.add(match.strip())

    if table_rows == 0 or not leads:
        raise RuntimeError(f'failed to parse "## 현재 총괄" table in AGENTS.md ({path})')
    return leads


def load_selected_tab(view_json_path: Path | str) -> str | None:
    """Return currently viewed Herdr tab ID from view.json (fail-closed on corruption)."""
    path = Path(view_json_path)
    try:
        raw = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as e:
        raise RuntimeError(f'failed to parse view.json ({path}): {e}') from e
    if not isinstance(raw, dict):
        raise RuntimeError(f'malformed view.json ({path}): root is not an object')
    spaces = raw.get('spaces')
    if not isinstance(spaces, dict):
        raise RuntimeError(f'malformed view.json ({path}): missing spaces mapping')
    active_space = raw.get('active')
    if active_space is None:
        return None
    if not isinstance(active_space, str):
        raise RuntimeError(f'malformed view.json ({path}): active space is not a string')
    active_tab = spaces.get(active_space)
    if active_tab is None:
        return None
    if not isinstance(active_tab, str):
        raise RuntimeError(f'malformed view.json ({path}): active tab is not a string')
    return active_tab.strip() or None


def _hc_ls(hc_bin: Any, label: str | None = None) -> tuple[bool, list[dict[str, Any]], str]:
    prefix = roles._cmd_prefix(hc_bin)
    argv = [*prefix, 'ls', '--json']
    if label:
        argv.extend(['--label', label])
    code, out, err = _run_cmd(argv, timeout=30)
    if code != 0:
        return False, [], f'hc ls failed (exit {code}): {err or "unavailable"}'
    try:
        payload = json.loads(out.decode('utf-8', 'replace'))
    except (ValueError, TypeError):
        return False, [], 'hc ls returned invalid json'
    if isinstance(payload, dict) and isinstance(payload.get('terminals'), list):
        terms = [t for t in payload['terminals'] if isinstance(t, dict)]
        return True, terms, 'ok'
    return False, [], 'hc ls returned malformed payload'


def _hc_get(hc_bin: Any, address: str) -> tuple[bool, dict[str, Any] | None, str]:
    prefix = roles._cmd_prefix(hc_bin)
    code, out, err = _run_cmd([*prefix, 'get', address, '--json'], timeout=15)
    if code != 0:
        return False, None, f'hc get failed (exit {code}): {err or "unavailable"}'
    try:
        info = json.loads(out.decode('utf-8', 'replace'))
    except (ValueError, TypeError):
        return False, None, 'hc get returned invalid json'
    if not isinstance(info, dict):
        return False, None, 'hc get returned non-object'
    return True, info, 'ok'


def _hc_read(hc_bin: Any, address: str) -> tuple[bool, str, str]:
    prefix = roles._cmd_prefix(hc_bin)
    code, out, err = _run_cmd([*prefix, 'read', address], timeout=15)
    if code != 0:
        return False, '', f'hc read failed (exit {code}): {err or "unavailable"}'
    return True, out.decode('utf-8', 'replace'), 'ok'


def _hc_kill(hc_bin: Any, address: str) -> tuple[bool, str]:
    prefix = roles._cmd_prefix(hc_bin)
    code, _, err = _run_cmd([*prefix, 'kill', address], timeout=15)
    if code != 0:
        return False, f'hc kill failed (exit {code}): {err or "unavailable"}'
    return True, 'ok'


def _extract_status_app_and_state(info: dict[str, Any]) -> tuple[str | None, str | None]:
    status = info.get('status')
    app: str | None = None
    state: str | None = None
    if isinstance(status, dict):
        raw_app = status.get('app')
        if isinstance(raw_app, str) and raw_app.strip():
            app = raw_app.strip()
        raw_state = status.get('state')
        if isinstance(raw_state, str) and raw_state.strip():
            state = raw_state.strip()
    elif isinstance(status, str) and status.strip():
        state = status.strip()
    if app is None:
        raw_agent = info.get('agent')
        if isinstance(raw_agent, str) and raw_agent.strip():
            app = raw_agent.strip()
    return app, state


def load_voice_linked_terminals(
    targets_json_path: Path | str | None,
    enabled_path: Path | str | None,
) -> set[str]:
    """Load terminals linked to Jarvis voice / smart-glasses bridges (fail-closed if corrupt)."""
    linked: set[str] = set()
    if targets_json_path is not None:
        tpath = Path(targets_json_path)
        if tpath.exists():
            try:
                raw = json.loads(tpath.read_text(encoding='utf-8'))
            except (OSError, ValueError) as e:
                raise RuntimeError(f'failed to parse jarvis-voice targets.json ({tpath}): {e}') from e
            if not isinstance(raw, dict):
                raise RuntimeError(f'malformed jarvis-voice targets.json ({tpath}): root is not an object')
            for top_key in ('lead', 'personal'):
                val = raw.get(top_key)
                if isinstance(val, str) and val.strip():
                    linked.add(val.strip())
            roles_map = raw.get('roles')
            if isinstance(roles_map, dict):
                for entry in roles_map.values():
                    if isinstance(entry, dict):
                        pane = entry.get('pane')
                        if isinstance(pane, str) and pane.strip():
                            linked.add(pane.strip())
    if enabled_path is not None:
        epath = Path(enabled_path)
        if epath.exists():
            try:
                text = epath.read_text(encoding='utf-8')
            except OSError as e:
                raise RuntimeError(f'failed to read jarvis-voice enabled ({epath}): {e}') from e
            for line in text.splitlines():
                stripped = line.strip()
                if stripped and not stripped.startswith('#'):
                    linked.add(stripped)
    return linked


def load_config_exclusions(state_dir: Path) -> tuple[set[str], set[str]]:
    """Load optional idle_close_exclude_panes / idle_close_exclude_spaces from config.json."""
    config_path = state_dir / 'config.json'
    if not config_path.exists():
        return set(), set()
    try:
        cfg = json.loads(config_path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as e:
        raise ValueError(f'invalid keeper config: {e}') from e
    if not isinstance(cfg, dict):
        raise ValueError('keeper config must be a JSON object')
    panes: set[str] = set()
    spaces: set[str] = set()
    raw_panes = cfg.get('idle_close_exclude_panes')
    if raw_panes is not None:
        if not isinstance(raw_panes, list):
            raise ValueError('idle_close_exclude_panes must be a list')
        for item in raw_panes:
            if isinstance(item, str) and item.strip():
                panes.add(item.strip())
    raw_spaces = cfg.get('idle_close_exclude_spaces')
    if raw_spaces is not None:
        if not isinstance(raw_spaces, list):
            raise ValueError('idle_close_exclude_spaces must be a list')
        for item in raw_spaces:
            if isinstance(item, str) and item.strip():
                spaces.add(item.strip())
    return panes, spaces


def _is_personal_desk(info: dict[str, Any], ls_entry: dict[str, Any]) -> bool:
    labels = info.get('labels') if isinstance(info.get('labels'), dict) else {}
    fg = info.get('foreground') if isinstance(info.get('foreground'), dict) else {}
    space_id = str(labels.get('herdr.space') or '').strip()
    if space_id == PERSONAL_DESK_SPACE_ID:
        return True
    fields = (
        info.get('cwd'),
        fg.get('cwd'),
        labels.get('where'),
        labels.get('ovis.pane'),
        info.get('name'),
        ls_entry.get('cwd'),
        ls_entry.get('where'),
        ls_entry.get('name'),
    )
    for val in fields:
        if not isinstance(val, str):
            continue
        low = val.lower()
        if (
            'personal-desk' in low
            or 'personal-inbox' in low
            or '개인비서' in val
            or '개인 비서' in val
        ):
            return True
    return False


def _inspect_screen(
    raw_text: str,
    app: str | None = None,
) -> tuple[str, str | None, str | None]:
    """Strip ANSI and check the last 25 lines for open prompts and unsent drafts.

    Returns (clean_text, skip_reason, detail).
    """
    clean_text = ANSI_ESCAPE_RE.sub('', raw_text)
    lines = clean_text.splitlines()
    tail = lines[-25:] if lines else []
    tail_blob = '\n'.join(tail)

    for pat in OPEN_PROMPT_PATTERNS:
        m = pat.search(tail_blob)
        if m:
            return clean_text, 'open_prompt', f'matched pattern: {m.group(0)}'

    for line in reversed(tail):
        m = PROMPT_LINE_RE.match(line)
        if m:
            remainder = m.group(1).strip()
            if remainder:
                if (
                    app in (None, 'antigravity')
                    and remainder in AGY_EMPTY_PROMPT_PLACEHOLDERS
                ):
                    break
                return clean_text, 'unsent_draft', 'non-empty text on prompt line'
            break

    return clean_text, None, None


def _normalize_screen_for_hash(clean_text: str, app: str | None = None) -> str:
    """Remove only the volatile suffix shared by agent screens, after safety checks."""
    lines = [line.rstrip() for line in clean_text.splitlines()]
    while lines:
        line = lines[-1]
        # Prompts (including AGY placeholders) can themselves contain mode or usage text.
        if PROMPT_LINE_RE.match(line):
            break
        if line and not (
            SCREEN_FOOTER_RE.match(line)
            or '(shift+tab to cycle)' in line
            or ('·' in line and CODEX_USAGE_RE.search(line))
        ):
            break
        lines.pop()
    return '\n'.join(lines)


def _load_process_table(
    ps_bin: Any = 'ps',
) -> tuple[bool, dict[int, list[dict[str, Any]]], str]:
    """Query OS process table once and build ppid -> children map (fail-closed)."""
    prefix = roles._cmd_prefix(ps_bin)
    code, out, err = _run_cmd([*prefix, '-eo', 'pid=,ppid=,stat=,comm=,args='], timeout=15)
    if code != 0:
        return False, {}, f'ps failed (exit {code}): {err or "unavailable"}'
    text = out.decode('utf-8', 'replace')
    children: dict[int, list[dict[str, Any]]] = collections.defaultdict(list)
    parsed = 0
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        parts = stripped.split(None, 4)
        if len(parts) < 4:
            continue
        try:
            pid = int(parts[0])
            ppid = int(parts[1])
        except ValueError:
            continue
        stat_str = parts[2]
        comm = parts[3]
        args = parts[4] if len(parts) >= 5 else comm
        children[ppid].append({
            'pid': pid,
            'ppid': ppid,
            'stat': stat_str,
            'comm': comm,
            'args': args,
        })
        parsed += 1
    if parsed == 0:
        return False, {}, 'ps returned no parseable processes'
    return True, children, 'ok'


def _is_ignored_mcp_process(proc: dict[str, Any]) -> bool:
    haystack = f"{proc.get('comm', '')} {proc.get('args', '')}".lower()
    return any(tok in haystack for tok in MCP_IGNORE_SUBSTRINGS)


def _find_blocking_child_processes(
    fg_pid: int,
    children_map: dict[int, list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    """Return non-zombie, non-MCP descendant processes of fg_pid."""
    blocking: list[dict[str, Any]] = []
    visited: set[int] = {fg_pid}
    queue = collections.deque(children_map.get(fg_pid, []))
    while queue:
        proc = queue.popleft()
        pid = proc['pid']
        if pid in visited:
            continue
        visited.add(pid)
        stat_str = str(proc.get('stat') or '')
        if 'Z' in stat_str.upper():
            continue
        if _is_ignored_mcp_process(proc):
            # Ignore this MCP server process AND its entire subtree.
            continue
        blocking.append(proc)
        for child in children_map.get(pid, []):
            if child['pid'] not in visited:
                queue.append(child)
    return blocking


def _run_lsof_paths(fg_pid: int, lsof_bin: Any = 'lsof') -> list[str]:
    prefix = roles._cmd_prefix(lsof_bin)
    code, out, _ = _run_cmd([*prefix, '-Fn', '-p', str(fg_pid)], timeout=15)
    if code != 0 and not out:
        return []
    paths: list[str] = []
    for raw_line in out.splitlines():
        if raw_line.startswith(b'n/'):
            paths.append(os.fsdecode(raw_line[1:]))
    return paths


def _extract_flag_value(argv: list[Any], flag_names: tuple[str, ...]) -> str | None:
    str_args = [str(x) for x in argv if x is not None]
    for i, tok in enumerate(str_args):
        for flag in flag_names:
            if tok == flag and i + 1 < len(str_args):
                val = str_args[i + 1].strip()
                if val and not val.startswith('-'):
                    return val
            elif tok.startswith(flag + '='):
                val = tok[len(flag) + 1:].strip()
                if val:
                    return val
    return None


def _extract_codex_resume_from_argv(argv: list[Any]) -> str | None:
    val = _extract_flag_value(argv, ('--resume',))
    if val:
        return val
    str_args = [str(x) for x in argv if x is not None]
    for i, tok in enumerate(str_args):
        if tok == 'resume' and i + 1 < len(str_args):
            cand = str_args[i + 1].strip()
            if cand and not cand.startswith('-'):
                return cand
    return None


def _read_claude_session_file(fg_pid: int, home: Path) -> dict[str, Any] | None:
    session_file = home / '.claude' / 'sessions' / f'{fg_pid}.json'
    if not session_file.is_file():
        return None
    try:
        raw = json.loads(session_file.read_text(encoding='utf-8'))
        return raw if isinstance(raw, dict) else None
    except (OSError, ValueError):
        return None


def resolve_resume_info(
    app: str,
    info: dict[str, Any],
    fg_pid: int,
    cwd: str,
    home: Path,
    lsof_bin: Any = 'lsof',
    claude_session: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Resolve and disk-verify resume ID + command for antigravity, claude-code, or codex."""
    fg = info.get('foreground') if isinstance(info.get('foreground'), dict) else {}
    fg_argv = fg.get('argv') if isinstance(fg.get('argv'), list) else []
    root_argv = info.get('argv') if isinstance(info.get('argv'), list) else []
    argv_sources = (fg_argv, root_argv)

    if app == 'antigravity':
        conv_id: str | None = None
        source = ''
        for argv in argv_sources:
            val = _extract_flag_value(argv, ('--conversation', '--resume'))
            if val and UUID_RE.fullmatch(val):
                conv_id = val
                source = 'argv'
                break

        if conv_id is None:
            lsof_paths = _run_lsof_paths(fg_pid, lsof_bin=lsof_bin)
            presence_ids: set[str] = set()
            conv_db_ids: set[str] = set()
            brain_ids: set[str] = set()
            for p in lsof_paths:
                m_pres = re.search(
                    r'/\.gemini/antigravity-cli/presence/(' + UUID_RE.pattern + r')\.lock$',
                    p,
                )
                if m_pres:
                    presence_ids.add(m_pres.group(1))
                    continue
                m_db = re.search(
                    r'/\.gemini/antigravity-cli/conversations/(' + UUID_RE.pattern + r')\.db(?:-(?:wal|shm))?$',
                    p,
                )
                if m_db:
                    conv_db_ids.add(m_db.group(1))
                    continue
                m_brain = re.search(
                    r'/\.gemini/antigravity-cli/brain/(' + UUID_RE.pattern + r')(?:/|$)',
                    p,
                )
                if m_brain:
                    brain_ids.add(m_brain.group(1))

            if len(presence_ids) == 1:
                conv_id = next(iter(presence_ids))
                source = 'lsof_presence'
            elif len(presence_ids) == 0 and len(conv_db_ids) == 1:
                conv_id = next(iter(conv_db_ids))
                source = 'lsof_conversations_db'
            elif len(presence_ids) == 0 and len(conv_db_ids) == 0 and len(brain_ids) == 1:
                conv_id = next(iter(brain_ids))
                source = 'lsof_brain'
            else:
                return None

        base = home / '.gemini' / 'antigravity-cli'
        brain_dir = base / 'brain' / conv_id
        conv_db = base / 'conversations' / f'{conv_id}.db'
        if not (brain_dir.is_dir() or conv_db.is_file()):
            return None
        return {
            'resume_id': conv_id,
            'source': source,
            'resume_command': f'cd {shlex.quote(cwd)} && agy --dangerously-skip-permissions --conversation {conv_id}',
            'rollout_path': None,
        }

    if app == 'claude-code':
        session_id: str | None = None
        source = ''
        lsof_jsonl: Path | None = None

        if isinstance(claude_session, dict):
            sid = claude_session.get('sessionId')
            if isinstance(sid, str) and sid.strip():
                candidate_sid = sid.strip()
                if '/' in candidate_sid or '\\' in candidate_sid:
                    return None
                session_id = candidate_sid
                source = 'claude_session_file'

        if session_id is None:
            for argv in argv_sources:
                val = _extract_flag_value(argv, ('--resume', '--session-id'))
                if val is not None:
                    if not val or '/' in val or '\\' in val:
                        return None
                    session_id = val
                    source = 'argv'
                    break

        if session_id is None:
            lsof_paths = _run_lsof_paths(fg_pid, lsof_bin=lsof_bin)
            found: dict[str, Path] = {}
            for p in lsof_paths:
                m = re.search(
                    r'/\.claude/projects/.+/(' + UUID_RE.pattern + r')\.jsonl$',
                    p,
                )
                if m:
                    found[m.group(1)] = Path(p)
            if len(found) == 1:
                session_id, lsof_jsonl = next(iter(found.items()))
                source = 'lsof_project_jsonl'
            else:
                return None

        if not session_id or '/' in session_id or '\\' in session_id:
            return None

        session_file = home / '.claude' / 'sessions' / f'{fg_pid}.json'
        projects_dir = home / '.claude' / 'projects'
        verified = False
        if (
            session_file.is_file()
            and isinstance(claude_session, dict)
            and claude_session.get('sessionId') == session_id
        ):
            verified = True
        if not verified and lsof_jsonl is not None and lsof_jsonl.is_file():
            verified = True
        if not verified and projects_dir.is_dir():
            target_name = f'{session_id}.jsonl'
            try:
                for candidate in projects_dir.rglob('*.jsonl'):
                    if candidate.name == target_name and candidate.is_file():
                        verified = True
                        break
            except OSError:
                verified = False
        if not verified:
            return None

        return {
            'resume_id': session_id,
            'source': source,
            'resume_command': f'cd {shlex.quote(cwd)} && claude --dangerously-skip-permissions --resume {shlex.quote(session_id)}',
            'rollout_path': None,
        }

    if app == 'codex':
        resume_id: str | None = None
        rollout_path: Path | None = None
        source = ''

        for argv in argv_sources:
            val = _extract_codex_resume_from_argv(argv)
            if val:
                resume_id = val
                source = 'argv'
                break

        if resume_id is None:
            lsof_paths = _run_lsof_paths(fg_pid, lsof_bin=lsof_bin)
            rollouts: set[str] = set()
            for p in lsof_paths:
                if '/.codex/sessions/' in p and p.endswith('.jsonl'):
                    rollouts.add(p)
            if len(rollouts) == 1:
                only = next(iter(rollouts))
                resume_id = only
                rollout_path = Path(only)
                source = 'lsof_rollout'
            else:
                return None

        sessions_dir = home / '.codex' / 'sessions'
        if rollout_path is not None:
            if not rollout_path.is_file():
                return None
        else:
            if not resume_id or '/' in resume_id or '\\' in resume_id:
                return None
            if not sessions_dir.is_dir():
                return None
            matches: list[Path] = []
            try:
                for cand in sessions_dir.rglob('*.jsonl'):
                    if resume_id in cand.name and cand.is_file():
                        matches.append(cand)
            except OSError:
                matches = []
            if len(matches) != 1:
                return None
            rollout_path = matches[0]

        return {
            'resume_id': resume_id,
            'source': source,
            'resume_command': f'cd {shlex.quote(cwd)} && codex resume {shlex.quote(resume_id)}',
            'rollout_path': str(rollout_path) if rollout_path is not None else None,
        }

    return None


def _to_epoch_seconds(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    val = float(value)
    if not math.isfinite(val) or val <= 0:
        return None
    # Milliseconds vs seconds heuristic (epoch ms > 1e11)
    if val > 1e11:
        return val / 1000.0
    return val


def _safe_mtime(path: Path) -> float | None:
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def _compute_last_activity_ts(
    app: str,
    info: dict[str, Any],
    home: Path,
    resume_info: dict[str, Any] | None,
    claude_session: dict[str, Any] | None,
) -> tuple[float | None, dict[str, float]]:
    """Compute conservative (most recent) activity timestamp across all sources."""
    status_ts = _to_epoch_seconds(info.get('status_ms'))
    if status_ts is None:
        return None, {}

    sources: dict[str, float] = {'status_ms': status_ts}

    if app == 'claude-code' and isinstance(claude_session, dict):
        for key in ('statusUpdatedAt', 'updatedAt'):
            ts = _to_epoch_seconds(claude_session.get(key))
            if ts is not None:
                sources[f'claude_{key}'] = ts

    if app == 'antigravity' and resume_info and resume_info.get('resume_id'):
        conv_id = str(resume_info['resume_id'])
        base = home / '.gemini' / 'antigravity-cli'
        for label, path in (
            ('agy_conv_db', base / 'conversations' / f'{conv_id}.db'),
            ('agy_conv_wal', base / 'conversations' / f'{conv_id}.db-wal'),
            ('agy_transcript', base / 'brain' / conv_id / '.system_generated' / 'logs' / 'transcript.jsonl'),
        ):
            mt = _safe_mtime(path)
            if mt is not None:
                sources[label] = mt

    if app == 'codex' and resume_info and resume_info.get('rollout_path'):
        mt = _safe_mtime(Path(str(resume_info['rollout_path'])))
        if mt is not None:
            sources['codex_rollout'] = mt

    return max(sources.values()), sources


def _load_activity_state(path: Path) -> dict[str, dict[str, Any]]:
    try:
        raw = json.loads(path.read_text(encoding='utf-8'))
        if isinstance(raw, dict):
            return {str(k_): v for k_, v in raw.items() if isinstance(v, dict)}
    except (OSError, ValueError):
        pass
    return {}


def _escape_md_cell(value: Any) -> str:
    text = str(value if value is not None else '')
    text = text.replace('\r\n', ' ').replace('\n', ' ').replace('\r', ' ')
    return text.replace('|', r'\|').strip()


def append_ledger_entry(
    ledger_path: Path,
    *,
    closed_at_kst: str,
    address: str,
    agent: str,
    label_where: str,
    tab_id: str,
    cwd: str,
    resume_id: str,
    close_mode: str,
    resume_command: str,
) -> None:
    """Append one row to the resume ledger with flush + fsync (never truncates)."""
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        needs_header = ledger_path.stat().st_size == 0
    except OSError:
        needs_header = True
    row = (
        '| '
        + ' | '.join(
            (
                _escape_md_cell(closed_at_kst),
                _escape_md_cell(address),
                _escape_md_cell(agent),
                _escape_md_cell(label_where),
                _escape_md_cell(tab_id),
                _escape_md_cell(cwd),
                _escape_md_cell(resume_id),
                _escape_md_cell(close_mode),
                f'`{_escape_md_cell(resume_command)}`',
            )
        )
        + ' |\n'
    )
    with ledger_path.open('a', encoding='utf-8') as f:
        if needs_header:
            f.write(LEDGER_HEADER)
        f.write(row)
        f.flush()
        os.fsync(f.fileno())


def _parse_memory_pressure_pct(text: str) -> float | None:
    m = re.search(r'System-wide memory free percentage:\s*(\d+(?:\.\d+)?)%', text)
    if not m:
        return None
    try:
        return float(m.group(1))
    except ValueError:
        return None


def _parse_swap_used_gb(text: str) -> float | None:
    m = re.search(r'used\s*=\s*([0-9]+(?:\.[0-9]+)?)\s*([KMGTP]?)', text)
    if not m:
        return None
    try:
        val = float(m.group(1))
    except ValueError:
        return None
    unit = m.group(2).upper()
    if unit == 'G':
        return val
    if unit == 'M' or unit == '':
        return val / 1024.0
    if unit == 'K':
        return val / (1024.0 * 1024.0)
    if unit == 'T':
        return val * 1024.0
    if unit == 'P':
        return val * 1024.0 * 1024.0
    return None


def measure_memory_snapshot(
    memory_pressure_bin: Any = 'memory_pressure',
    sysctl_bin: Any = 'sysctl',
) -> dict[str, Any]:
    """Measure system memory free %, total RAM GB, and swap used GB."""
    mp_prefix = roles._cmd_prefix(memory_pressure_bin)
    sc_prefix = roles._cmd_prefix(sysctl_bin)

    free_pct: float | None = None
    c1, o1, _ = _run_cmd([*mp_prefix, '-Q'], timeout=15)
    if c1 == 0:
        free_pct = _parse_memory_pressure_pct(o1.decode('utf-8', 'replace'))

    total_ram_bytes: int | None = None
    c2, o2, _ = _run_cmd([*sc_prefix, '-n', 'hw.memsize'], timeout=15)
    if c2 == 0:
        try:
            total_ram_bytes = int(o2.decode('utf-8', 'replace').strip())
        except ValueError:
            total_ram_bytes = None

    swap_used_gb: float | None = None
    c3, o3, _ = _run_cmd([*sc_prefix, 'vm.swapusage'], timeout=15)
    if c3 == 0:
        swap_used_gb = _parse_swap_used_gb(o3.decode('utf-8', 'replace'))

    total_ram_gb = (total_ram_bytes / GIB) if total_ram_bytes else None
    free_ram_gb = (
        total_ram_gb * (free_pct / 100.0)
        if (total_ram_gb is not None and free_pct is not None)
        else None
    )
    return {
        'free_pct': free_pct,
        'total_ram_bytes': total_ram_bytes,
        'total_ram_gb': round(total_ram_gb, 3) if total_ram_gb is not None else None,
        'free_ram_gb': round(free_ram_gb, 3) if free_ram_gb is not None else None,
        'swap_used_gb': round(swap_used_gb, 3) if swap_used_gb is not None else None,
    }


def format_inbox_log_line(
    now_ts: float,
    closed_count: int,
    mem_before: dict[str, Any] | None,
    mem_after: dict[str, Any] | None,
    ledger_path: Path | str,
) -> str:
    """Format the 1-line summary appended to Studio_base dashboard/inbox-log.md."""
    kst_str = _format_kst_timestamp(now_ts)
    before = mem_before or {}
    after = mem_after or {}

    sb = before.get('swap_used_gb')
    sa = after.get('swap_used_gb')
    if isinstance(sb, (int, float)) and isinstance(sa, (int, float)):
        swap_freed = sb - sa
        swap_part = f'swap {sb:.2f}→{sa:.2f} GB, 회수 {swap_freed:+.2f} GB'
    else:
        swap_part = 'swap N/A'

    pb = before.get('free_pct')
    pa = after.get('free_pct')
    fb = before.get('free_ram_gb')
    fa = after.get('free_ram_gb')
    if (
        isinstance(pb, (int, float))
        and isinstance(pa, (int, float))
        and isinstance(fb, (int, float))
        and isinstance(fa, (int, float))
    ):
        free_delta = fa - fb
        mem_part = f'메모리 여유 {pb:.0f}%→{pa:.0f}%, {free_delta:+.2f} GB'
    elif isinstance(pb, (int, float)) and isinstance(pa, (int, float)):
        mem_part = f'메모리 여유 {pb:.0f}%→{pa:.0f}%'
    else:
        mem_part = '메모리 여유 N/A'

    return (
        f'- {kst_str} | t550 작업폴더 관리 총괄 | '
        f'유휴 에이전트 자동 정리 {closed_count}건 완료 '
        f'({swap_part} · {mem_part}) | 장부: {ledger_path}'
    )


def append_inbox_log_line(inbox_log_path: Path, line: str) -> None:
    inbox_log_path.parent.mkdir(parents=True, exist_ok=True)
    needs_leading_newline = False
    try:
        if inbox_log_path.stat().st_size > 0:
            with inbox_log_path.open('rb') as rf:
                rf.seek(-1, os.SEEK_END)
                needs_leading_newline = rf.read(1) != b'\n'
    except OSError:
        needs_leading_newline = False
    with inbox_log_path.open('a', encoding='utf-8') as f:
        if needs_leading_newline:
            f.write('\n')
        f.write(line.rstrip('\n') + '\n')
        f.flush()
        os.fsync(f.fileno())


def _argv_is_shell(argv: Any) -> bool:
    if not isinstance(argv, list) or not argv:
        return False
    first = str(argv[0] or '').strip()
    if not first:
        return False
    return os.path.basename(first) in SHELL_BASENAMES


def _is_shell_root(info: dict[str, Any]) -> bool:
    return _argv_is_shell(info.get('argv'))


def _count_live_local_panes_in_tab(
    tab_id: str,
    target_addr: str,
    hc_bin: Any,
    live_local_addrs: list[str],
    get_cache: dict[str, dict[str, Any]],
    killed_addrs: set[str],
) -> int:
    """Count live local panes sharing tab_id (fail-closed -> returns 0 on ambiguity)."""
    if not tab_id:
        return 0

    def _get_cached(addr: str) -> dict[str, Any] | None:
        if addr in get_cache:
            return get_cache[addr]
        ok, data, _ = _hc_get(hc_bin, addr)
        if ok and data is not None:
            get_cache[addr] = data
            return data
        return None

    # Fast path: hc ls --json --label herdr.tab=<tab_id>
    ok, labeled_terms, _ = _hc_ls(hc_bin, label=f'herdr.tab={tab_id}')
    if ok:
        live_in_tab: list[str] = []
        for term in labeled_terms:
            addr = str(term.get('address') or '')
            if not addr or '/' in addr or addr in killed_addrs:
                continue
            if term.get('state') != 'live':
                continue
            # Verify tab label when present on ls entry or via hc get
            labels = term.get('labels') if isinstance(term.get('labels'), dict) else None
            if labels is not None:
                if labels.get('herdr.tab') != tab_id:
                    continue
            elif addr != target_addr:
                detail = _get_cached(addr)
                if not detail or detail.get('state') != 'live':
                    continue
                d_labels = detail.get('labels') if isinstance(detail.get('labels'), dict) else {}
                if d_labels.get('herdr.tab') != tab_id:
                    continue
            live_in_tab.append(addr)
        if target_addr in live_in_tab:
            return len(set(live_in_tab))

    # Fallback: scan live local panes via hc get (cached)
    matched: set[str] = set()
    for addr in live_local_addrs:
        if addr in killed_addrs:
            continue
        detail = _get_cached(addr)
        if not detail or detail.get('state') != 'live':
            continue
        labels = detail.get('labels') if isinstance(detail.get('labels'), dict) else {}
        if labels.get('herdr.tab') == tab_id:
            matched.add(addr)
    return len(matched)


def run_close_idle_sessions(
    *,
    hours: float | None = None,
    dry_run: bool = True,
    apply: bool = False,
    state_dir: Path | str = k.STATE,
    ledger_path: Path | str | None = None,
    inbox_log: Path | str = DEFAULT_INBOX_LOG,
    roles_json: Path | str = DEFAULT_ROLES_JSON,
    agents_md: Path | str = DEFAULT_AGENTS_MD,
    view_json: Path | str = DEFAULT_VIEW_JSON,
    voice_targets_json: Path | str | None = None,
    voice_enabled_path: Path | str | None = None,
    no_inbox_log: bool = False,
    now: float | int | dt.datetime | None = None,
    home: Path | str | None = None,
    self_terminal_id: str | None = None,
    hc_bin: Any = 'hc',
    ps_bin: Any = 'ps',
    lsof_bin: Any = 'lsof',
    memory_pressure_bin: Any = 'memory_pressure',
    sysctl_bin: Any = 'sysctl',
    kill_fn: Callable[[int, int], Any] = os.kill,
    alive_fn: Callable[[int], bool] = _default_pid_alive,
    sleep_fn: Callable[[float], Any] = time.sleep,
    monotonic_fn: Callable[[], float] = time.monotonic,
    sigterm_timeout: float = DEFAULT_SIGTERM_TIMEOUT,
    sigterm_poll: float = DEFAULT_SIGTERM_POLL,
    settle_seconds: float = DEFAULT_SETTLE_SECONDS,
) -> dict[str, Any]:
    """Evaluate and optionally close finished, idle local agent sessions safely."""
    effective_apply = bool(apply and not dry_run)
    effective_dry_run = not effective_apply

    state_root = Path(state_dir)
    home_dir = Path(home) if home is not None else Path.home()
    ledger = Path(ledger_path) if ledger_path is not None else (state_root / LEDGER_FILENAME)
    inbox = Path(inbox_log)
    activity_path = state_root / ACTIVITY_STATE_FILENAME
    now_ts = _now_ts(now)

    # 1. Validate threshold hours (fail-closed)
    threshold_hours = resolve_threshold_hours(hours, state_root)

    # 2. Load protected lead sets, voice/smart-glasses links, config exclusions & selected tab (fail-closed)
    roles_leads = load_lead_terminals_from_roles_json(roles_json)
    agents_leads = load_lead_terminals_from_agents_md(agents_md)
    lead_terminals = roles_leads | agents_leads
    eff_voice_targets = (
        Path(voice_targets_json)
        if voice_targets_json is not None
        else (home_dir / DEFAULT_VOICE_TARGETS_REL)
    )
    eff_voice_enabled = (
        Path(voice_enabled_path)
        if voice_enabled_path is not None
        else (home_dir / DEFAULT_VOICE_ENABLED_REL)
    )
    voice_linked_terminals = load_voice_linked_terminals(eff_voice_targets, eff_voice_enabled)
    config_excluded_panes, config_excluded_spaces = load_config_exclusions(state_root)
    selected_tab = load_selected_tab(view_json)

    self_ids = {SELF_PROTECTED_TERMINAL}
    env_tid = (
        self_terminal_id
        if self_terminal_id is not None
        else os.environ.get('HC_TERMINAL_ID', '')
    )
    if isinstance(env_tid, str) and env_tid.strip():
        self_ids.add(env_tid.strip())

    # 3. Query Herdr terminal list (fail-closed)
    hc_ok, all_terminals, hc_err = _hc_ls(hc_bin)
    if not hc_ok:
        raise RuntimeError(hc_err)

    # 4. Query OS process table once (fail-closed on ps failure when inspecting candidates)
    ps_ok, children_map, ps_err = _load_process_table(ps_bin=ps_bin)

    # Pre-index live parent relationships and live local addresses
    live_parents: set[str] = set()
    live_local_addrs: list[str] = []
    for term in all_terminals:
        addr = str(term.get('address') or '')
        if not addr:
            continue
        if term.get('state') == 'live':
            parent = term.get('parent')
            if isinstance(parent, str) and parent.strip():
                live_parents.add(parent.strip())
            if '/' not in addr:
                live_local_addrs.append(addr)

    # Measure memory before closing
    mem_before = measure_memory_snapshot(
        memory_pressure_bin=memory_pressure_bin,
        sysctl_bin=sysctl_bin,
    )

    activity_state = _load_activity_state(activity_path)
    new_activity_state = {k_: dict(v) for k_, v in activity_state.items()}
    get_cache: dict[str, dict[str, Any]] = {}
    killed_addrs: set[str] = set()

    results: list[dict[str, Any]] = []
    skipped_no_id: list[dict[str, Any]] = []
    closed_entries: list[dict[str, Any]] = []

    # First pass: collect `hc get` for potential live local agent panes and update live_parents
    candidate_ls_entries: list[tuple[str, dict[str, Any], str | None]] = []
    for term in all_terminals:
        addr = str(term.get('address') or '')
        if not addr:
            continue
        if term.get('state') != 'live':
            results.append({
                'address': addr,
                'status': 'skipped',
                'reason': 'not_live',
            })
            continue
        if '/' in addr:
            results.append({
                'address': addr,
                'status': 'skipped',
                'reason': 'remote_machine',
            })
            continue

        ls_app, _ = _extract_status_app_and_state(term)
        if ls_app is not None and ls_app not in AGENT_APPS:
            results.append({
                'address': addr,
                'agent': ls_app,
                'status': 'skipped',
                'reason': 'non_agent',
            })
            continue

        candidate_ls_entries.append((addr, term, ls_app))

    for addr, term, _ in candidate_ls_entries:
        ok_get, info, err_get = _hc_get(hc_bin, addr)
        if not ok_get or info is None:
            results.append({
                'address': addr,
                'status': 'skipped',
                'reason': 'hc_get_failed',
                'detail': err_get,
            })
            continue
        get_cache[addr] = info
        if info.get('state') == 'live':
            p_addr = info.get('parent')
            if isinstance(p_addr, str) and p_addr.strip():
                live_parents.add(p_addr.strip())

    # Second pass: evaluate every candidate against all fail-closed safety guards
    for addr, term, _ in candidate_ls_entries:
        if addr not in get_cache:
            continue
        info = get_cache[addr]
        labels = info.get('labels') if isinstance(info.get('labels'), dict) else {}
        fg = info.get('foreground') if isinstance(info.get('foreground'), dict) else {}
        app, status_state = _extract_status_app_and_state(info)
        cwd = str(fg.get('cwd') or info.get('cwd') or term.get('cwd') or '')
        tab_id = str(labels.get('herdr.tab') or '')
        label_where = str(
            labels.get('ovis.pane')
            or labels.get('where')
            or term.get('where')
            or info.get('name')
            or ''
        )

        item: dict[str, Any] = {
            'address': addr,
            'agent': app,
            'status_state': status_state,
            'cwd': cwd,
            'tab': tab_id,
            'label': label_where,
            'status': 'skipped',
            'reason': '',
        }

        if info.get('state') != 'live':
            item['reason'] = 'not_live'
            results.append(item)
            continue

        if app not in AGENT_APPS:
            item['reason'] = 'non_agent'
            results.append(item)
            continue

        # Lead & self protections
        if addr in self_ids:
            item['reason'] = 'self_terminal'
            results.append(item)
            continue
        if addr in lead_terminals:
            item['reason'] = 'lead_terminal'
            results.append(item)
            continue
        if '총괄' in str(labels.get('ovis.pane') or ''):
            item['reason'] = 'lead_label'
            results.append(item)
            continue
        if str(labels.get('board.view') or '').strip():
            item['reason'] = 'board_view'
            results.append(item)
            continue

        # Personal desk, smart-glasses/voice-linked, and explicit config exclusions
        if _is_personal_desk(info, term):
            item['reason'] = 'personal_desk'
            results.append(item)
            continue
        if addr in voice_linked_terminals:
            item['reason'] = 'voice_linked'
            results.append(item)
            continue
        space_id = str(labels.get('herdr.space') or '').strip()
        if addr in config_excluded_panes or (space_id and space_id in config_excluded_spaces):
            item['reason'] = 'config_excluded'
            results.append(item)
            continue

        # Selected tab protection
        if selected_tab and tab_id == selected_tab:
            item['reason'] = 'selected_tab'
            results.append(item)
            continue

        # Status check (done or idle only)
        if status_state not in ('done', 'idle'):
            item['reason'] = 'status_working' if status_state == 'working' else 'status_not_idle'
            results.append(item)
            continue

        fg_pid = fg.get('pid')
        if isinstance(fg_pid, bool) or not isinstance(fg_pid, int) or fg_pid <= 0:
            item['reason'] = 'missing_fg_pid'
            results.append(item)
            continue
        item['fg_pid'] = fg_pid

        claude_session = (
            _read_claude_session_file(fg_pid, home_dir)
            if app == 'claude-code'
            else None
        )
        if isinstance(claude_session, dict) and claude_session.get('status') == 'working':
            item['reason'] = 'status_working'
            results.append(item)
            continue

        # Child Herdr pane protection
        if addr in live_parents:
            item['reason'] = 'live_child_pane'
            results.append(item)
            continue

        # OS child process protection (fail-closed if ps failed)
        if not ps_ok:
            item['reason'] = 'ps_failed'
            item['detail'] = ps_err
            results.append(item)
            continue
        blocking_children = _find_blocking_child_processes(fg_pid, children_map)
        if blocking_children:
            item['reason'] = 'running_child_process'
            item['blocking_children'] = [
                {'pid': p['pid'], 'comm': p['comm'], 'args': p['args'][:120]}
                for p in blocking_children[:5]
            ]
            results.append(item)
            continue

        # Screen read: open prompt / unsent draft / activity hash
        read_ok, raw_screen, read_err = _hc_read(hc_bin, addr)
        if not read_ok:
            item['reason'] = 'read_failed'
            item['detail'] = read_err
            results.append(item)
            continue

        clean_screen, screen_skip_reason, screen_detail = _inspect_screen(raw_screen, app=app)
        normalized_screen = _normalize_screen_for_hash(clean_screen, app=app)
        screen_hash = hashlib.sha256(normalized_screen.encode('utf-8')).hexdigest()

        prev_act = activity_state.get(addr)
        recent_screen_change = False
        if isinstance(prev_act, dict) and isinstance(prev_act.get('hash'), str):
            if prev_act['hash'] != screen_hash:
                new_activity_state[addr] = {
                    'hash': screen_hash,
                    'changed_at': now_ts,
                    'seen_at': now_ts,
                    'fg_pid': fg_pid,
                }
                recent_screen_change = True
            else:
                changed_at = prev_act.get('changed_at')
                new_activity_state[addr] = {
                    'hash': screen_hash,
                    'changed_at': changed_at,
                    'seen_at': now_ts,
                    'fg_pid': fg_pid,
                }
                if (
                    isinstance(changed_at, (int, float))
                    and not isinstance(changed_at, bool)
                    and ((now_ts - float(changed_at)) / 3600.0) < threshold_hours
                ):
                    recent_screen_change = True
        else:
            new_activity_state[addr] = {
                'hash': screen_hash,
                'changed_at': None,
                'seen_at': now_ts,
                'fg_pid': fg_pid,
            }

        if screen_skip_reason is not None:
            item['reason'] = screen_skip_reason
            if screen_detail:
                item['detail'] = screen_detail
            results.append(item)
            continue

        # Resolve resume info (needed both for mtime checks and ledger)
        resume_info = resolve_resume_info(
            app=app,
            info=info,
            fg_pid=fg_pid,
            cwd=cwd,
            home=home_dir,
            lsof_bin=lsof_bin,
            claude_session=claude_session,
        )

        # Conservative idle-time calculation
        last_activity_ts, activity_sources = _compute_last_activity_ts(
            app=app,
            info=info,
            home=home_dir,
            resume_info=resume_info,
            claude_session=claude_session,
        )
        if last_activity_ts is None:
            item['reason'] = 'missing_status_ms'
            results.append(item)
            continue

        idle_hours = (now_ts - last_activity_ts) / 3600.0
        item['idle_hours'] = round(idle_hours, 4)
        item['activity_sources'] = activity_sources

        if recent_screen_change:
            item['reason'] = 'recent_screen_activity'
            results.append(item)
            continue

        if idle_hours < threshold_hours:
            item['reason'] = 'below_threshold'
            results.append(item)
            continue

        # Resume ID is mandatory before closing
        if resume_info is None:
            item['reason'] = 'no_resume_id'
            results.append(item)
            skipped_no_id.append(dict(item))
            continue

        item['resume_id'] = resume_info['resume_id']
        item['resume_source'] = resume_info['source']
        item['resume_command'] = resume_info['resume_command']

        # Determine close mode
        root_pid = info.get('pid')
        if isinstance(root_pid, bool) or not isinstance(root_pid, int) or root_pid <= 0:
            item['reason'] = 'missing_root_pid'
            results.append(item)
            continue
        item['root_pid'] = root_pid

        if root_pid != fg_pid:
            if not _is_shell_root(info):
                item['reason'] = 'non_shell_root'
                results.append(item)
                continue
            close_mode = 'stop_agent_keep_shell'
        else:
            if _argv_is_shell(fg.get('argv')):
                item['reason'] = 'fg_is_shell'
                results.append(item)
                continue
            tab_live_count = _count_live_local_panes_in_tab(
                tab_id=tab_id,
                target_addr=addr,
                hc_bin=hc_bin,
                live_local_addrs=live_local_addrs,
                get_cache=get_cache,
                killed_addrs=killed_addrs,
            )
            item['tab_live_count'] = tab_live_count
            if not tab_id or tab_live_count < 2:
                item['reason'] = 'sole_pane_no_shell'
                results.append(item)
                continue
            close_mode = 'kill_pane_no_shell'

        item['close_mode'] = close_mode

        if effective_dry_run:
            item['status'] = 'would_close'
            item['reason'] = 'eligible_dry_run'
            results.append(item)
            continue

        # Final pre-close recheck via fresh `hc get` and `view.json`
        recheck_ok, fresh_info, recheck_err = _hc_get(hc_bin, addr)
        if not recheck_ok or fresh_info is None:
            item['reason'] = 'recheck_failed'
            item['detail'] = recheck_err
            results.append(item)
            continue
        fresh_app, fresh_state = _extract_status_app_and_state(fresh_info)
        fresh_fg = fresh_info.get('foreground') if isinstance(fresh_info.get('foreground'), dict) else {}
        fresh_labels = fresh_info.get('labels') if isinstance(fresh_info.get('labels'), dict) else {}
        fresh_tab_id = str(fresh_labels.get('herdr.tab') or tab_id)
        if (
            fresh_info.get('state') != 'live'
            or fresh_app != app
            or fresh_state not in ('done', 'idle')
            or fresh_info.get('pid') != root_pid
            or fresh_fg.get('pid') != fg_pid
            or fresh_info.get('status_ms') != info.get('status_ms')
        ):
            item['reason'] = 'recheck_changed'
            results.append(item)
            continue
        if close_mode == 'kill_pane_no_shell' and _argv_is_shell(fresh_fg.get('argv')):
            item['reason'] = 'fg_is_shell'
            results.append(item)
            continue

        try:
            fresh_selected_tab = load_selected_tab(view_json)
        except RuntimeError as e:
            item['reason'] = 'recheck_view_failed'
            item['detail'] = str(e)
            results.append(item)
            continue
        if fresh_selected_tab and (tab_id == fresh_selected_tab or fresh_tab_id == fresh_selected_tab):
            item['reason'] = 'selected_tab'
            results.append(item)
            continue

        # Re-verify tab live count right before kill_pane_no_shell
        if close_mode == 'kill_pane_no_shell':
            tab_live_now = _count_live_local_panes_in_tab(
                tab_id=tab_id,
                target_addr=addr,
                hc_bin=hc_bin,
                live_local_addrs=live_local_addrs,
                get_cache=get_cache,
                killed_addrs=killed_addrs,
            )
            item['tab_live_count'] = tab_live_now
            if tab_live_now < 2:
                item['reason'] = 'sole_pane_no_shell'
                results.append(item)
                continue

        # Record to append-only ledger BEFORE sending SIGTERM / hc kill
        closed_at_kst = _format_kst_timestamp(now_ts)
        append_ledger_entry(
            ledger,
            closed_at_kst=closed_at_kst,
            address=addr,
            agent=app,
            label_where=label_where,
            tab_id=tab_id,
            cwd=cwd,
            resume_id=resume_info['resume_id'],
            close_mode=close_mode,
            resume_command=resume_info['resume_command'],
        )
        item['ledger_recorded'] = True

        if close_mode == 'stop_agent_keep_shell':
            try:
                kill_fn(fg_pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            except OSError as e:
                item['status'] = 'error'
                item['reason'] = 'kill_error'
                item['detail'] = str(e)
                results.append(item)
                continue

            deadline = monotonic_fn() + max(0.0, float(sigterm_timeout))
            exited = not alive_fn(fg_pid)
            while not exited and monotonic_fn() < deadline:
                sleep_fn(sigterm_poll)
                exited = not alive_fn(fg_pid)

            after_ok, after_info, _ = _hc_get(hc_bin, addr)
            item['shell_kept'] = bool(after_ok and after_info and after_info.get('state') == 'live')
            if not exited:
                item['status'] = 'timeout'
                item['reason'] = 'sigterm_timeout'
                results.append(item)
                continue

            item['status'] = 'closed'
            item['reason'] = 'closed'
            closed_entries.append(item)
            results.append(item)
        else:
            kill_ok, kill_err = _hc_kill(hc_bin, addr)
            if not kill_ok:
                item['status'] = 'error'
                item['reason'] = 'hc_kill_failed'
                item['detail'] = kill_err
                results.append(item)
                continue
            killed_addrs.add(addr)
            item['shell_kept'] = False
            item['status'] = 'closed'
            item['reason'] = 'closed'
            closed_entries.append(item)
            results.append(item)

    closed_count = len(closed_entries)
    would_close_count = sum(1 for r in results if r.get('status') == 'would_close')

    mem_after: dict[str, Any] | None = None
    inbox_log_written = False
    inbox_log_line: str | None = None

    if not effective_dry_run:
        if closed_count > 0:
            if settle_seconds > 0:
                sleep_fn(settle_seconds)
            mem_after = measure_memory_snapshot(
                memory_pressure_bin=memory_pressure_bin,
                sysctl_bin=sysctl_bin,
            )
            inbox_log_line = format_inbox_log_line(
                now_ts=now_ts,
                closed_count=closed_count,
                mem_before=mem_before,
                mem_after=mem_after,
                ledger_path=ledger,
            )
            if not no_inbox_log:
                append_inbox_log_line(inbox, inbox_log_line)
                inbox_log_written = True

        # Persist screen activity hashes only when not dry-run
        live_keep = set(live_local_addrs) - killed_addrs
        pruned_activity = {
            addr_key: val
            for addr_key, val in new_activity_state.items()
            if addr_key in live_keep
        }
        k.atomic_json(activity_path, pruned_activity)

    summary_reasons = dict(
        collections.Counter(
            r.get('reason') or r.get('status') or 'unknown' for r in results
        )
    )
    report: dict[str, Any] = {
        'ok': not any(r.get('status') == 'error' for r in results),
        'timestamp': dt.datetime.fromtimestamp(now_ts, tz=dt.timezone.utc).isoformat(),
        'timestamp_kst': _format_kst_timestamp(now_ts),
        'dry_run': effective_dry_run,
        'apply': effective_apply,
        'threshold_hours': threshold_hours,
        'selected_tab': selected_tab,
        'lead_count': len(lead_terminals),
        'ledger_path': str(ledger),
        'inbox_log_path': str(inbox),
        'inbox_log_written': inbox_log_written,
        'inbox_log_line': inbox_log_line,
        'closed_count': closed_count,
        'would_close_count': would_close_count,
        'skipped_no_id_count': len(skipped_no_id),
        'skipped_no_id': skipped_no_id,
        'memory_before': mem_before,
        'memory_after': mem_after,
        'summary_reasons': summary_reasons,
        'results': results,
    }

    if not effective_dry_run:
        k.atomic_json(state_root / LATEST_REPORT_FILENAME, report)

    return report
