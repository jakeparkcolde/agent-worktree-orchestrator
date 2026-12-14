from __future__ import annotations

import datetime as dt
import hashlib
import io
import json
import math
import os
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
KEEPER_DIR = REPO_ROOT / 'keeper'
KEEPER_SCRIPT = KEEPER_DIR / 'keeper.py'

if str(KEEPER_DIR) not in sys.path:
    sys.path.insert(0, str(KEEPER_DIR))

import idle_sessions as idle

k = idle.k

NOW_TS = 1_800_000_000.0  # Fixed deterministic timestamp for tests

AGY_CONTENT = (
    '작업 완료\n'
    '────────────────────────────────────────────────────────────────────\n'
    '> Auto mode: edits & safe commands auto-approved (shift+tab to cycle)'
)
AGY_SCREEN = AGY_CONTENT + (
    '\n────────────────────────────────────────────────────────────────────\n'
    '? for shortcuts                                 auto · Gemini 4 Neon · high\n'
    '📌 t5z2 · 글래스 앱개발 │ 🤖 Gemini 4 Neon (High) │ CW: 🔋 ░░░░░░░░░░ 0% │ ⚡ 69% / 85% / 100%\n'
    '📁 smart-glasses-studio │ 🔀 main │ 📊 +0 M2 ?6\n'
    '[hc] incomplete: older output may be missing\n'
)
AGY_REFRESHED = (
    AGY_SCREEN.replace('69% / 85% / 100%', '12% / 40% / 100%')
    .replace('+0 M2 ?6', '+3 M9 ?12')
    .replace('Neon · high', 'Neon · low')
    .replace('older output may be missing', 'output truncated')
)


def _ms_hours_ago(hours: float) -> int:
    return int((NOW_TS - hours * 3600.0) * 1000.0)


def _write_stub_script(path: Path, body: str) -> list[str]:
    path.write_text(body, encoding='utf-8')
    return [sys.executable, str(path)]


def _make_fake_hc(base: Path, state_file: Path, log_file: Path) -> list[str]:
    script = base / 'fake_hc.py'
    body = f"""from __future__ import annotations
import json, sys
from pathlib import Path

STATE = Path({str(state_file)!r})
LOG = Path({str(log_file)!r})

def log(args):
    with LOG.open('a', encoding='utf-8') as f:
        f.write(json.dumps(args, ensure_ascii=False) + '\\n')

def main():
    args = sys.argv[1:]
    log(args)
    data = json.loads(STATE.read_text(encoding='utf-8'))
    if not args:
        sys.exit(2)
    cmd = args[0]
    if cmd == 'ls':
        label = None
        if '--label' in args:
            idx = args.index('--label')
            if idx + 1 < len(args):
                label = args[idx + 1]
        terms = list(data.get('ls', []))
        if label and '=' in label:
            lk, lv = label.split('=', 1)
            filtered = []
            gets = data.get('get', {{}})
            for t in terms:
                addr = t.get('address')
                info = gets.get(addr, {{}})
                labels = info.get('labels') or t.get('labels') or {{}}
                if labels.get(lk) == lv:
                    filtered.append(t)
            terms = filtered
        print(json.dumps({{'terminals': terms}}, ensure_ascii=False))
        return
    if cmd == 'get':
        addr = args[1]
        gets = data.get('get', {{}})
        seq = data.get('get_seq', {{}}).get(addr)
        if seq:
            info = seq.pop(0)
            STATE.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
            if info is None:
                sys.stderr.write('not found\\n')
                sys.exit(1)
            print(json.dumps(info, ensure_ascii=False))
            return
        if addr not in gets or gets[addr] is None:
            sys.stderr.write('not found\\n')
            sys.exit(1)
        print(json.dumps(gets[addr], ensure_ascii=False))
        return
    if cmd == 'read':
        addr = args[1]
        reads = data.get('read', {{}})
        if addr not in reads or reads[addr] is None:
            sys.stderr.write('read failed\\n')
            sys.exit(1)
        sys.stdout.write(reads[addr])
        return
    if cmd == 'kill':
        addr = args[1]
        if addr in data.get('kill_fail', []):
            sys.stderr.write('kill denied\\n')
            sys.exit(1)
        for t in data.get('ls', []):
            if t.get('address') == addr:
                t['state'] = 'exited'
        if addr in data.get('get', {{}}) and data['get'][addr]:
            data['get'][addr]['state'] = 'exited'
        STATE.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
        print('ok')
        return
    sys.stderr.write(f'unsupported hc cmd: {{cmd}}\\n')
    sys.exit(2)

if __name__ == '__main__':
    main()
"""
    return _write_stub_script(script, body)


def _make_fake_ps(base: Path, lines: list[str] | None, exit_code: int = 0) -> list[str]:
    script = base / f'fake_ps_{exit_code}.py'
    out_text = '\n'.join(lines or []) + ('\n' if lines else '')
    body = f"""from __future__ import annotations
import sys
sys.stdout.write({out_text!r})
sys.exit({exit_code})
"""
    return _write_stub_script(script, body)


def _make_fake_lsof(base: Path, pid_to_paths: dict[int, list[str]]) -> list[str]:
    script = base / 'fake_lsof.py'
    body = f"""from __future__ import annotations
import sys
MAPPING = {pid_to_paths!r}
pid = None
args = sys.argv[1:]
for i, a in enumerate(args):
    if a == '-p' and i + 1 < len(args):
        pid = int(args[i + 1])
paths = MAPPING.get(pid, [])
for p in paths:
    sys.stdout.write('n' + p + '\\n')
"""
    return _write_stub_script(script, body)


def _make_fake_memory_bins(
    base: Path,
    free_pcts: list[int],
    swap_used_mbs: list[float],
    memsize_bytes: int = 128 * (1024 ** 3),
) -> tuple[list[str], list[str]]:
    base.mkdir(parents=True, exist_ok=True)
    counter_file = base / 'mem_counter.json'
    counter_file.write_text(
        json.dumps({'mp': 0, 'swap': 0}),
        encoding='utf-8',
    )
    mp_script = base / 'fake_mp.py'
    mp_body = f"""from __future__ import annotations
import json
from pathlib import Path
C = Path({str(counter_file)!r})
PCTS = {free_pcts!r}
d = json.loads(C.read_text(encoding='utf-8'))
idx = min(d['mp'], len(PCTS) - 1)
d['mp'] += 1
C.write_text(json.dumps(d), encoding='utf-8')
print(f'System-wide memory free percentage: {{PCTS[idx]}}%')
"""
    sc_script = base / 'fake_sysctl.py'
    sc_body = f"""from __future__ import annotations
import json, sys
from pathlib import Path
C = Path({str(counter_file)!r})
SWAPS = {swap_used_mbs!r}
args = sys.argv[1:]
if args == ['-n', 'hw.memsize']:
    print({memsize_bytes})
elif args == ['vm.swapusage']:
    d = json.loads(C.read_text(encoding='utf-8'))
    idx = min(d['swap'], len(SWAPS) - 1)
    d['swap'] += 1
    C.write_text(json.dumps(d), encoding='utf-8')
    used = SWAPS[idx]
    print(f'vm.swapusage: total = 40960.00M  used = {{used:.2f}}M  free = {{40960.0 - used:.2f}}M  (encrypted)')
else:
    sys.exit(1)
"""
    return _write_stub_script(mp_script, mp_body), _write_stub_script(sc_script, sc_body)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


class ScreenHashTests(unittest.TestCase):
    def test_footer_refresh_preserves_normalized_screen_and_hash(self):
        codex = (
            '› Ask Codex to do anything\n\n'
            '  상태를 3줄로 요약하기 · GPT-6.3-Astra high · 0.177.3 · Context 6% used · weekly 53% left · Studio_base · main\n'
            '  ← for agents · ? for shortcuts                  ⚠ 1 warning · f2 to view\n'
            '[hc] incomplete: older output may be missing\n'
        )
        claude = (
            'Done\n❯\n⏵⏵ bypass permissions on (shift+tab to cycle)\n'
            '📌 worker │ ⚡ 69%\n📁 repo │ 🔀 main │ 📊 +1\n'
        )
        cases = (
            ('antigravity', AGY_SCREEN, AGY_REFRESHED, AGY_CONTENT),
            ('codex', codex, codex.replace('53%', '41%').replace('1 warning', '2 warnings'),
             '› Ask Codex to do anything'),
            ('claude-code', claude, claude.replace('bypass permissions on', 'plan mode on')
             .replace('69%', '12%').replace('main', 'feature'), 'Done\n❯'),
        )
        for app, before, after, expected in cases:
            with self.subTest(app=app):
                first = idle._normalize_screen_for_hash(before, app=app)
                second = idle._normalize_screen_for_hash(after, app=app)
                self.assertEqual(first, expected)
                self.assertEqual(second, first)
                self.assertEqual(_sha256(first), _sha256(second))

    def test_only_recognized_footer_suffix_is_removed(self):
        for footer in (
            '📌 worker CW: 15%', '📌 worker ⚡ 42%', '📁 repo │ 📊 +1', '⏵ mode',
            'plan mode (shift+tab to cycle)', 'GPT · 5h 25% left',
            'weekly 53% left · main', 'GPT · Context 6% used',
        ):
            with self.subTest(footer=footer):
                screen = f'  body  \n\n>\t\n  ━━━━━━━━━━\n  {footer}\n\n? for shortcuts\n \n'
                self.assertEqual(idle._normalize_screen_for_hash(screen), '  body\n\n>')
        for line in ('weekly 53% left', '📁 repo │ notes', '📌 note', '---------', 'Unknown status'):
            with self.subTest(line=line):
                screen = f'>\n📌 worker │ ⚡ 50%\n{line}'
                self.assertEqual(idle._normalize_screen_for_hash(screen + '\n? for shortcuts'), screen)

    def test_drafts_and_modals_remain_visible_to_inspection_and_hash(self):
        footer = '\n? for shortcuts\n[hc] incomplete: older output may be missing'
        baseline = idle._normalize_screen_for_hash('Done\n>' + footer)
        for text, reason in (
            ('> hello', 'unsent_draft'),
            ('  ❯ draft (shift+tab to cycle)', 'unsent_draft'),
            ('› draft · weekly 41% left', 'unsent_draft'),
            ('>\nAllow once', 'open_prompt'),
            ('>\nTrust this folder', 'open_prompt'),
        ):
            with self.subTest(text=text):
                clean, skip, _ = idle._inspect_screen(f'Done\n\x1b[32m{text}\x1b[0m{footer}')
                self.assertEqual(skip, reason)
                self.assertEqual(clean, f'Done\n{text}{footer}')
                normalized = idle._normalize_screen_for_hash(clean)
                self.assertEqual(normalized, f'Done\n{text}')
                self.assertNotEqual(_sha256(normalized), _sha256(baseline))


class IdleSessionsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='keeper-idle-sessions-')
        self.base = Path(self.tmp.name)
        self.home = self.base / 'home'
        self.home.mkdir()
        self.state_dir = self.base / 'state'
        self.state_dir.mkdir()
        self.ledger = self.state_dir / 'idle-closed-sessions.md'
        self.inbox_log = self.base / 'inbox-log.md'
        self.inbox_log.write_text('# Inbox\n- 2026-12-06 10:00 KST | init\n', encoding='utf-8')
        self.hc_state_file = self.base / 'hc_state.json'
        self.hc_log_file = self.base / 'hc_calls.jsonl'

        self.roles_json = self.base / 'roles.json'
        self.roles_json.write_text(
            json.dumps(
                {
                    'schema_version': 1,
                    'roles': [
                        {'id': 'overall-lead', 'role': '전체 총괄', 'terminal': 't5y3'},
                        {'id': 'worktree-lead', 'role': '작업폴더 관리 총괄', 'terminal': 't550'},
                        {'id': 'dev-lead', 'role': '개발 프로젝트 총괄', 'terminal': 't54z'},
                    ],
                },
                ensure_ascii=False,
            ),
            encoding='utf-8',
        )

        self.agents_md = self.base / 'AGENTS.md'
        self.agents_md.write_text(
            """# Studio Base

## 현재 총괄 (2026-12-06 실측)

| 영역 | 총괄 | 창 | 모델 | 작업 홈 |
|---|---|---|---|---|
| 전체 총괄 | 전체 총괄 | t5y3 | Claude | Studio_base |
| 강의 스튜디오 | 강의 스튜디오 총괄 | t5cg / t5vd (Claude Fable 5.2) / t5yr / t5kf / t5k3 / t5cy | AGY | Studio_base |
| 경영 스튜디오 | 경영 스튜디오 총괄 | t617 (+ 탭 t618~t61h) | AGY | ~/management-studio |
| 일손 맥미니 | CEO 총괄 | macmini-1/t5 | Claude | /Users/jake_mini |

## 조직과 경로
- 기타
""",
            encoding='utf-8',
        )

        self.view_json = self.base / 'view.json'
        self.view_json.write_text(
            json.dumps(
                {
                    'active': 'sp_active',
                    'spaces': {
                        'sp_active': 'tb_selected',
                        'sp_other': 'tb_other',
                    },
                },
                ensure_ascii=False,
            ),
            encoding='utf-8',
        )

        self.hc_bin = _make_fake_hc(self.base, self.hc_state_file, self.hc_log_file)
        self.ps_bin = _make_fake_ps(self.base, ['    1     0 Ss   /sbin/launchd /sbin/launchd'])
        self.lsof_bin = _make_fake_lsof(self.base, {})
        self.mp_bin, self.sysctl_bin = _make_fake_memory_bins(
            self.base,
            free_pcts=[75, 79],
            swap_used_mbs=[20480.0, 18432.0],
        )

    def tearDown(self):
        self.tmp.cleanup()

    def _set_hc_state(self, state: dict):
        self.hc_state_file.write_text(json.dumps(state, ensure_ascii=False), encoding='utf-8')

    def _hc_calls(self) -> list[list[str]]:
        if not self.hc_log_file.exists():
            return []
        return [
            json.loads(line)
            for line in self.hc_log_file.read_text(encoding='utf-8').splitlines()
            if line.strip()
        ]

    def _make_pane(
        self,
        addr: str,
        *,
        app: str = 'antigravity',
        status_state: str = 'done',
        hours_ago: float = 8.0,
        root_pid: int = 1000,
        fg_pid: int = 2000,
        root_argv: list[str] | None = None,
        fg_argv: list[str] | None = None,
        cwd: str = '/Users/test/work',
        tab: str = 'tb_other',
        ovis_pane: str = 'Worker Pane',
        where: str = 'Work / Worker',
        board_view: str | None = None,
        parent: str | None = None,
        name: str = 'worker',
        state: str = 'live',
    ) -> tuple[dict, dict]:
        ls_entry = {
            'address': addr,
            'agent': app,
            'cwd': cwd,
            'name': name,
            'state': state,
            'status': status_state,
            'where': where,
        }
        if parent is not None:
            ls_entry['parent'] = parent
        labels = {
            'herdr.tab': tab,
            'ovis.pane': ovis_pane,
            'where': where,
        }
        if board_view is not None:
            labels['board.view'] = board_view
        get_entry = {
            'address': addr,
            'argv': root_argv if root_argv is not None else ['/bin/zsh', '-l'],
            'cwd': cwd,
            'foreground': {
                'argv': fg_argv if fg_argv is not None else ['agy'],
                'cwd': cwd,
                'name': app,
                'pid': fg_pid,
            },
            'labels': labels,
            'name': name,
            'parent': parent,
            'pid': root_pid,
            'state': state,
            'status': {'app': app, 'state': status_state},
            'status_ms': _ms_hours_ago(hours_ago),
        }
        return ls_entry, get_entry

    def _create_agy_brain(self, conv_id: str, mtime_hours_ago: float | None = 8.0) -> Path:
        bdir = self.home / '.gemini' / 'antigravity-cli' / 'brain' / conv_id
        bdir.mkdir(parents=True, exist_ok=True)
        if mtime_hours_ago is not None:
            ts = NOW_TS - mtime_hours_ago * 3600.0
            os.utime(bdir, (ts, ts))
        return bdir

    def _run(self, **overrides):
        kwargs = dict(
            dry_run=True,
            apply=False,
            state_dir=self.state_dir,
            ledger_path=self.ledger,
            inbox_log=self.inbox_log,
            roles_json=self.roles_json,
            agents_md=self.agents_md,
            view_json=self.view_json,
            now=NOW_TS,
            home=self.home,
            self_terminal_id='t_self',
            hc_bin=self.hc_bin,
            ps_bin=self.ps_bin,
            lsof_bin=self.lsof_bin,
            memory_pressure_bin=self.mp_bin,
            sysctl_bin=self.sysctl_bin,
            kill_fn=lambda pid, sig: None,
            alive_fn=lambda pid: False,
            sleep_fn=lambda sec: None,
            settle_seconds=0.0,
        )
        kwargs.update(overrides)
        return idle.run_close_idle_sessions(**kwargs)

    # 1. Lead exclusions & AGENTS.md slash/parenthetical parsing
    def test_lead_exclusions_and_subtab_distinction(self):
        # Verify AGENTS.md parser specifically includes slash-separated leads and excludes (+ 탭 t618~t61h)
        parsed = idle.load_lead_terminals_from_agents_md(self.agents_md)
        for lead_id in ('t5y3', 't5cg', 't5vd', 't5yr', 't5kf', 't5k3', 't5cy', 't617', 'macmini-1/t5'):
            self.assertIn(lead_id, parsed)
        for subtab_id in ('t618', 't619', 't61h'):
            self.assertNotIn(subtab_id, parsed)

        conv_sub = '11111111-1111-4111-8111-111111111111'
        self._create_agy_brain(conv_sub)

        panes = [
            self._make_pane('t54z', ovis_pane='Normal Name'),               # roles.json
            self._make_pane('t5vd', ovis_pane='Normal Name'),               # AGENTS.md slash-separated
            self._make_pane('t617', ovis_pane='Normal Name'),               # AGENTS.md before (+ 탭 ...)
            self._make_pane('t900', ovis_pane='마케팅 총괄 (Neon)'),        # ovis.pane contains 총괄
            self._make_pane('t901', ovis_pane='Board', board_view='main'),  # board.view set
            self._make_pane('t550', ovis_pane='Worktree'),                  # protected t550
            self._make_pane('t_self', ovis_pane='Self'),                    # self HC_TERMINAL_ID
            self._make_pane(                                                 # subtab t618 is NOT a lead!
                't618',
                ovis_pane='경영 · 재무',
                fg_argv=['agy', '--conversation', conv_sub],
                fg_pid=2618,
            ),
        ]
        self._set_hc_state({
            'ls': [p[0] for p in panes],
            'get': {p[0]['address']: p[1] for p in panes},
            'read': {p[0]['address']: 'Done.\n>\n' for p in panes},
        })

        report = self._run(dry_run=True)
        by_addr = {r['address']: r for r in report['results']}
        self.assertEqual(by_addr['t54z']['reason'], 'lead_terminal')
        self.assertEqual(by_addr['t5vd']['reason'], 'lead_terminal')
        self.assertEqual(by_addr['t617']['reason'], 'lead_terminal')
        self.assertEqual(by_addr['t900']['reason'], 'lead_label')
        self.assertEqual(by_addr['t901']['reason'], 'board_view')
        self.assertEqual(by_addr['t550']['reason'], 'self_terminal')
        self.assertEqual(by_addr['t_self']['reason'], 'self_terminal')
        self.assertEqual(by_addr['t618']['status'], 'would_close')
        self.assertEqual(report['would_close_count'], 1)

    def test_fail_closed_on_corrupt_protection_files(self):
        self._set_hc_state({'ls': [], 'get': {}, 'read': {}})
        bad_roles = self.base / 'bad_roles.json'
        bad_roles.write_text('{not json', encoding='utf-8')
        with self.assertRaises(RuntimeError):
            self._run(roles_json=bad_roles)

        bad_agents = self.base / 'bad_agents.md'
        bad_agents.write_text('# No table here\n', encoding='utf-8')
        with self.assertRaises(RuntimeError):
            self._run(agents_md=bad_agents)

        bad_view = self.base / 'bad_view.json'
        bad_view.write_text('{"active": "x"}', encoding='utf-8')
        with self.assertRaises(RuntimeError):
            self._run(view_json=bad_view)

    # 2. Working, open prompt, unsent draft, child pane, OS child process (MCP allowed!)
    def test_working_prompts_draft_and_child_protections(self):
        conv_mcp = '22222222-2222-4222-8222-222222222222'
        conv_quote = '22222222-2222-4222-8222-222222222223'
        self._create_agy_brain(conv_mcp)
        self._create_agy_brain(conv_quote)

        # Claude working in session json despite hc status done
        claude_sess_dir = self.home / '.claude' / 'sessions'
        claude_sess_dir.mkdir(parents=True)
        (claude_sess_dir / '3002.json').write_text(
            json.dumps({'pid': 3002, 'sessionId': 'cl-work', 'status': 'working'}),
            encoding='utf-8',
        )

        panes = [
            self._make_pane('t101', status_state='working', fg_pid=3001),
            self._make_pane('t102', app='claude-code', status_state='done', fg_pid=3002),
            self._make_pane('t103', fg_pid=3003),  # Allow once
            self._make_pane('t104', fg_pid=3004),  # Trust this folder
            self._make_pane('t105', fg_pid=3005),  # Enter to select
            self._make_pane('t106', fg_pid=3006),  # unsent draft
            self._make_pane('t107', fg_pid=3007),  # read failed
            self._make_pane('t108', fg_pid=3008),  # has live child pane t108c
            self._make_pane('t108c', app='python3', status_state='idle', parent='t108', fg_pid=3088),
            self._make_pane('t109', fg_pid=3009),  # running OS child process (pytest)
            self._make_pane('t110', fg_pid=3010, fg_argv=['agy', '--conversation', conv_mcp]),  # only MCP subtree + zombie -> ALLOWED
            self._make_pane('t111', fg_pid=3011, fg_argv=['agy', '--conversation', conv_quote]),  # blockquote above empty prompt -> ALLOWED
        ]
        self._set_hc_state({
            'ls': [p[0] for p in panes],
            'get': {p[0]['address']: p[1] for p in panes},
            'read': {
                't101': 'working...\n',
                't102': '❯\xa0\n',
                't103': 'Permission check\n❯ 1. Allow once\n  2. Deny\n',
                't104': 'Do you want to proceed?\nTrust this folder\n',
                't105': 'Choose an option (Enter to select)\n',
                't106': 'All done.\n❯ 아직 쓰는 중\n',
                't107': None,
                't108': 'Done\n>\n',
                't109': 'Done\n>\n',
                't110': 'Done\n>\n',
                't111': '> quoted line from docs\n\nAll done.\n>\n',
            },
        })

        ps_bin = _make_fake_ps(
            self.base,
            [
                '    1     0 Ss   /sbin/launchd /sbin/launchd',
                ' 3009  1000 S    agy /Users/x/.local/bin/agy',
                ' 4009  3009 S    python3 python3 -m pytest tests/',
                ' 3010  1000 S    agy /Users/x/.local/bin/agy',
                ' 4010  3010 S    node node /Users/x/agentnote/server/mcp/index.mjs',
                ' 4011  4010 S    python3 python3 helper_under_mcp.py',
                ' 4012  3010 Z    sh (sh)',
            ],
        )

        report = self._run(dry_run=True, ps_bin=ps_bin)
        by_addr = {r['address']: r for r in report['results']}
        self.assertEqual(by_addr['t101']['reason'], 'status_working')
        self.assertEqual(by_addr['t102']['reason'], 'status_working')
        self.assertEqual(by_addr['t103']['reason'], 'open_prompt')
        self.assertEqual(by_addr['t104']['reason'], 'open_prompt')
        self.assertEqual(by_addr['t105']['reason'], 'open_prompt')
        self.assertEqual(by_addr['t106']['reason'], 'unsent_draft')
        self.assertEqual(by_addr['t107']['reason'], 'read_failed')
        self.assertEqual(by_addr['t108']['reason'], 'live_child_pane')
        self.assertEqual(by_addr['t109']['reason'], 'running_child_process')
        self.assertEqual(by_addr['t110']['status'], 'would_close')
        self.assertEqual(by_addr['t111']['status'], 'would_close')

        # ps failure must fail closed
        bad_ps = _make_fake_ps(self.base, [], exit_code=1)
        rep_bad_ps = self._run(dry_run=True, ps_bin=bad_ps)
        by_addr_bad = {r['address']: r for r in rep_bad_ps['results']}
        self.assertEqual(by_addr_bad['t110']['reason'], 'ps_failed')

    # 3. Missing / ambiguous / unverified resume ID -> skipped & reported, 0 kills, 0 ledger
    def test_no_resume_id_skipped_and_reported(self):
        ambig_a = '33333333-3333-4333-8333-333333333331'
        ambig_b = '33333333-3333-4333-8333-333333333332'
        missing_disk = '33333333-3333-4333-8333-333333333339'
        self._create_agy_brain(ambig_a)
        self._create_agy_brain(ambig_b)

        panes = [
            self._make_pane('t201', fg_pid=4101, fg_argv=['agy']),  # no lsof, no argv
            self._make_pane('t202', fg_pid=4102, fg_argv=['agy']),  # 2 brain dirs in lsof -> ambiguous
            self._make_pane('t203', fg_pid=4103, fg_argv=['agy', '--conversation', missing_disk]),  # missing on disk
        ]
        self._set_hc_state({
            'ls': [p[0] for p in panes],
            'get': {p[0]['address']: p[1] for p in panes},
            'read': {p[0]['address']: '>\n' for p in panes},
        })
        lsof_bin = _make_fake_lsof(
            self.base,
            {
                4102: [
                    f'{self.home}/.gemini/antigravity-cli/brain/{ambig_a}',
                    f'{self.home}/.gemini/antigravity-cli/brain/{ambig_b}',
                ],
            },
        )
        kills: list[tuple[int, int]] = []
        report = self._run(
            dry_run=False,
            apply=True,
            lsof_bin=lsof_bin,
            kill_fn=lambda pid, sig: kills.append((pid, sig)),
        )
        self.assertEqual(report['closed_count'], 0)
        self.assertEqual(report['skipped_no_id_count'], 3)
        self.assertEqual({x['address'] for x in report['skipped_no_id']}, {'t201', 't202', 't203'})
        self.assertEqual(kills, [])
        self.assertFalse(self.ledger.exists())
        self.assertFalse(report['inbox_log_written'])

    # 4. AGY / Claude / Codex resume ID extraction + ledger written BEFORE kill + append-only
    def test_resume_id_extraction_and_ledger_before_kill(self):
        agy_pres_id = '44444444-4444-4444-8444-444444444441'
        agy_db_id = '44444444-4444-4444-8444-444444444442'
        agy_argv_id = '44444444-4444-4444-8444-444444444443'
        agy_noise_id = '44444444-4444-4444-8444-444444444499'
        claude_sess_id = '55555555-5555-4555-8555-555555555551'
        claude_argv_id = '55555555-5555-4555-8555-555555555552'
        codex_rollout = self.home / '.codex' / 'sessions' / '2026' / '12' / '05' / 'rollout-2026-12-05T01-00-00-aaaa.jsonl'
        codex_argv_rollout = self.home / '.codex' / 'sessions' / '2026' / '12' / '05' / 'rollout-2026-12-05T02-00-00-bbbb1234.jsonl'

        old_ts = NOW_TS - 8 * 3600.0
        self._create_agy_brain(agy_pres_id)
        conv_db = self.home / '.gemini' / 'antigravity-cli' / 'conversations' / f'{agy_db_id}.db'
        conv_db.parent.mkdir(parents=True, exist_ok=True)
        conv_db.write_bytes(b'sqlite')
        os.utime(conv_db, (old_ts, old_ts))
        self._create_agy_brain(agy_argv_id)

        cs_dir = self.home / '.claude' / 'sessions'
        cs_dir.mkdir(parents=True, exist_ok=True)
        cs_file = cs_dir / '5004.json'
        cs_file.write_text(
            json.dumps({
                'pid': 5004,
                'sessionId': claude_sess_id,
                'status': 'idle',
                'statusUpdatedAt': _ms_hours_ago(8.0),
            }),
            encoding='utf-8',
        )
        cp_file = self.home / '.claude' / 'projects' / 'projA' / f'{claude_argv_id}.jsonl'
        cp_file.parent.mkdir(parents=True, exist_ok=True)
        cp_file.write_text('{}\n', encoding='utf-8')
        os.utime(cp_file, (old_ts, old_ts))

        codex_rollout.parent.mkdir(parents=True, exist_ok=True)
        codex_rollout.write_text('{}\n', encoding='utf-8')
        os.utime(codex_rollout, (old_ts, old_ts))
        codex_argv_rollout.write_text('{}\n', encoding='utf-8')
        os.utime(codex_argv_rollout, (old_ts, old_ts))

        panes = [
            self._make_pane('t301', app='antigravity', fg_pid=5001, fg_argv=['agy']),
            self._make_pane('t302', app='antigravity', fg_pid=5002, fg_argv=['agy']),
            self._make_pane('t303', app='antigravity', fg_pid=5003, fg_argv=['agy', '--conversation', agy_argv_id]),
            self._make_pane('t304', app='claude-code', fg_pid=5004, fg_argv=['claude']),
            self._make_pane('t305', app='claude-code', fg_pid=5005, fg_argv=['claude', '--resume', claude_argv_id]),
            self._make_pane('t306', app='codex', fg_pid=5006, fg_argv=['codex']),
            self._make_pane('t307', app='codex', fg_pid=5007, fg_argv=['codex', 'resume', 'bbbb1234']),
        ]
        self._set_hc_state({
            'ls': [p[0] for p in panes],
            'get': {p[0]['address']: p[1] for p in panes},
            'read': {p[0]['address']: '❯\xa0\n' for p in panes},
        })
        lsof_bin = _make_fake_lsof(
            self.base,
            {
                5001: [
                    f'{self.home}/.gemini/antigravity-cli/presence/{agy_pres_id}.lock',
                    f'{self.home}/.gemini/antigravity-cli/brain/{agy_pres_id}',
                    f'{self.home}/.gemini/antigravity-cli/brain/{agy_noise_id}',
                ],
                5002: [
                    f'{self.home}/.gemini/antigravity-cli/conversations/{agy_db_id}.db',
                    f'{self.home}/.gemini/antigravity-cli/conversations/{agy_db_id}.db-wal',
                ],
                5006: [str(codex_rollout)],
            },
        )

        # Verify ledger ALREADY contains the resume ID at the moment kill_fn is invoked!
        pid_to_expected_id = {
            5001: agy_pres_id,
            5002: agy_db_id,
            5003: agy_argv_id,
            5004: claude_sess_id,
            5005: claude_argv_id,
            5006: str(codex_rollout),
            5007: 'bbbb1234',
        }
        killed_pids: list[int] = []

        def checked_kill(pid: int, sig: int):
            self.assertEqual(sig, signal.SIGTERM)
            self.assertTrue(self.ledger.is_file(), 'ledger must be written BEFORE SIGTERM')
            ledger_text = self.ledger.read_text(encoding='utf-8')
            self.assertIn(pid_to_expected_id[pid], ledger_text)
            killed_pids.append(pid)

        # Pre-seed an existing ledger row to verify append-only preservation
        idle.append_ledger_entry(
            self.ledger,
            closed_at_kst='2026-12-05 10:00 KST',
            address='t000',
            agent='antigravity',
            label_where='Old',
            tab_id='tb0',
            cwd='/tmp',
            resume_id='existing-row-id',
            close_mode='stop_agent_keep_shell',
            resume_command='cd /tmp && agy --conversation existing-row-id',
        )

        report = self._run(
            dry_run=False,
            apply=True,
            lsof_bin=lsof_bin,
            kill_fn=checked_kill,
        )
        self.assertTrue(report['ok'])
        self.assertEqual(report['closed_count'], 7)
        self.assertEqual(set(killed_pids), set(pid_to_expected_id.keys()))

        by_addr = {r['address']: r for r in report['results']}
        self.assertEqual(by_addr['t301']['resume_source'], 'lsof_presence')
        self.assertEqual(by_addr['t302']['resume_source'], 'lsof_conversations_db')
        self.assertEqual(by_addr['t303']['resume_source'], 'argv')
        self.assertEqual(by_addr['t304']['resume_source'], 'claude_session_file')
        self.assertEqual(by_addr['t305']['resume_source'], 'argv')
        self.assertEqual(by_addr['t306']['resume_source'], 'lsof_rollout')
        self.assertEqual(by_addr['t307']['resume_source'], 'argv')

        ledger_text = self.ledger.read_text(encoding='utf-8')
        self.assertEqual(ledger_text.count('| 종료 시각(KST) |'), 1)  # header not duplicated
        self.assertIn('existing-row-id', ledger_text)
        for rid in pid_to_expected_id.values():
            self.assertIn(rid, ledger_text)

    # 5. Shell-kept SIGTERM vs sole-agent hc kill vs sole pane protection vs SIGTERM timeout
    def test_close_modes_shell_kept_vs_kill_pane_and_timeout(self):
        c1 = '66666666-6666-4666-8666-666666666661'
        c2 = '66666666-6666-4666-8666-666666666662'
        c3 = '66666666-6666-4666-8666-666666666663'
        c4 = '66666666-6666-4666-8666-666666666664'
        c5 = '66666666-6666-4666-8666-666666666665'
        c6 = '66666666-6666-4666-8666-666666666666'
        for cid in (c1, c2, c3, c4, c5, c6):
            self._create_agy_brain(cid)

        panes = [
            # Shell wrapper: root_pid != fg_pid, root is /bin/zsh -> SIGTERM, shell kept
            self._make_pane('t401', root_pid=6001, fg_pid=6101, root_argv=['/bin/zsh', '-l'], fg_argv=['agy', '--conversation', c1], tab='tb_shell'),
            # Sole agent in tab with 2 panes (t402 + t403): first gets hc kill, second must be protected as sole_pane_no_shell!
            self._make_pane('t402', root_pid=6102, fg_pid=6102, root_argv=['agy', '--conversation', c2], fg_argv=['agy', '--conversation', c2], tab='tb_pair'),
            self._make_pane('t403', root_pid=6103, fg_pid=6103, root_argv=['agy', '--conversation', c3], fg_argv=['agy', '--conversation', c3], tab='tb_pair'),
            # Sole agent in its own solo tab -> skipped sole_pane_no_shell
            self._make_pane('t404', root_pid=6104, fg_pid=6104, root_argv=['agy', '--conversation', c4], fg_argv=['agy', '--conversation', c4], tab='tb_solo'),
            # Shell wrapper where process ignores SIGTERM -> sigterm_timeout, NO SIGKILL!
            self._make_pane('t405', root_pid=6005, fg_pid=6105, root_argv=['-zsh'], fg_argv=['agy', '--conversation', c5], tab='tb_timeout'),
            # Non-shell root with different fg_pid -> non_shell_root skipped
            self._make_pane('t406', root_pid=6006, fg_pid=6106, root_argv=['/usr/bin/python3', 'runner.py'], fg_argv=['agy', '--conversation', c6], tab='tb_nonshell'),
        ]
        self._set_hc_state({
            'ls': [p[0] for p in panes],
            'get': {p[0]['address']: p[1] for p in panes},
            'read': {p[0]['address']: '>\n' for p in panes},
        })

        signals_sent: list[tuple[int, int]] = []
        clock = [0.0]

        def fake_monotonic() -> float:
            return clock[0]

        def fake_sleep(sec: float):
            clock[0] += sec

        report = self._run(
            dry_run=False,
            apply=True,
            kill_fn=lambda pid, sig: signals_sent.append((pid, sig)),
            alive_fn=lambda pid: pid == 6105,  # 6105 never exits
            sleep_fn=fake_sleep,
            monotonic_fn=fake_monotonic,
            sigterm_timeout=1.0,
            sigterm_poll=0.2,
        )
        by_addr = {r['address']: r for r in report['results']}

        self.assertEqual(by_addr['t401']['status'], 'closed')
        self.assertEqual(by_addr['t401']['close_mode'], 'stop_agent_keep_shell')
        self.assertTrue(by_addr['t401']['shell_kept'])

        self.assertEqual(by_addr['t402']['status'], 'closed')
        self.assertEqual(by_addr['t402']['close_mode'], 'kill_pane_no_shell')
        self.assertFalse(by_addr['t402']['shell_kept'])

        # t403 was the second pane in tb_pair; after t402 was killed, t403 is the sole remaining pane -> protected!
        self.assertEqual(by_addr['t403']['status'], 'skipped')
        self.assertEqual(by_addr['t403']['reason'], 'sole_pane_no_shell')

        self.assertEqual(by_addr['t404']['status'], 'skipped')
        self.assertEqual(by_addr['t404']['reason'], 'sole_pane_no_shell')

        self.assertEqual(by_addr['t405']['status'], 'timeout')
        self.assertEqual(by_addr['t405']['reason'], 'sigterm_timeout')
        self.assertNotIn((6105, signal.SIGKILL), signals_sent)
        self.assertIn((6105, signal.SIGTERM), signals_sent)

        self.assertEqual(by_addr['t406']['status'], 'skipped')
        self.assertEqual(by_addr['t406']['reason'], 'non_shell_root')

        kill_cmds = [c for c in self._hc_calls() if c and c[0] == 'kill']
        self.assertEqual(kill_cmds, [['kill', 't402']])
        self.assertEqual(report['closed_count'], 2)

    # 6. Remote machines, non-agents, personal-desk, selected tab
    def test_remote_non_agent_personal_desk_and_selected_tab_excluded(self):
        c_ok = '77777777-7777-4777-8777-777777777771'
        self._create_agy_brain(c_ok)

        panes = [
            self._make_pane('macmini/t40', fg_pid=7001),
            self._make_pane('macmini-1/t5', fg_pid=7002),
            self._make_pane('windows/t1', fg_pid=7003),
            self._make_pane('t501', app='zsh', fg_pid=7004),
            self._make_pane('t502', app='python3', fg_pid=7005),
            self._make_pane('t503', app='node', fg_pid=7006),
            self._make_pane('t504', cwd='/Users/x/orca/projects/personal-desk', fg_pid=7007),
            self._make_pane('t505', ovis_pane='개인비서 보조', fg_pid=7008),
            self._make_pane('t506', tab='tb_selected', fg_pid=7009, fg_argv=['agy', '--conversation', c_ok]),
            self._make_pane('t507', tab='tb_other', fg_pid=7010, fg_argv=['agy', '--conversation', c_ok]),
        ]
        self._set_hc_state({
            'ls': [p[0] for p in panes],
            'get': {p[0]['address']: p[1] for p in panes},
            'read': {p[0]['address']: '>\n' for p in panes},
        })

        report = self._run(dry_run=True)
        by_addr = {r['address']: r for r in report['results']}
        self.assertEqual(by_addr['macmini/t40']['reason'], 'remote_machine')
        self.assertEqual(by_addr['macmini-1/t5']['reason'], 'remote_machine')
        self.assertEqual(by_addr['windows/t1']['reason'], 'remote_machine')
        self.assertEqual(by_addr['t501']['reason'], 'non_agent')
        self.assertEqual(by_addr['t502']['reason'], 'non_agent')
        self.assertEqual(by_addr['t503']['reason'], 'non_agent')
        self.assertEqual(by_addr['t504']['reason'], 'personal_desk')
        self.assertEqual(by_addr['t505']['reason'], 'personal_desk')
        self.assertEqual(by_addr['t506']['reason'], 'selected_tab')
        self.assertEqual(by_addr['t507']['status'], 'would_close')

    # 7. Threshold boundaries (5.99h vs 6.00h), custom --hours, config.json, screen hash tracking, mtime conservatism
    def test_threshold_boundaries_config_and_screen_activity(self):
        c1 = '88888888-8888-4888-8888-888888888881'
        c2 = '88888888-8888-4888-8888-888888888882'
        c3 = '88888888-8888-4888-8888-888888888883'
        self._create_agy_brain(c1)
        self._create_agy_brain(c2)
        self._create_agy_brain(c3)
        # Recent WAL mtime for c3 (1 hour ago) even though status_ms is 10 hours ago
        wal = self.home / '.gemini' / 'antigravity-cli' / 'conversations' / f'{c3}.db-wal'
        wal.parent.mkdir(parents=True, exist_ok=True)
        wal.write_bytes(b'wal')
        recent_ts = NOW_TS - 1.0 * 3600.0
        os.utime(wal, (recent_ts, recent_ts))

        panes = [
            self._make_pane('t601', hours_ago=5.99, fg_pid=8001, fg_argv=['agy', '--conversation', c1]),
            self._make_pane('t602', hours_ago=6.00, fg_pid=8002, fg_argv=['agy', '--conversation', c2]),
            self._make_pane('t603', hours_ago=10.0, fg_pid=8003, fg_argv=['agy', '--conversation', c3]),
        ]
        self._set_hc_state({
            'ls': [p[0] for p in panes],
            'get': {p[0]['address']: p[1] for p in panes},
            'read': {'t601': 'screen1\n>\n', 't602': 'screen2\n>\n', 't603': 'screen3\n>\n'},
        })

        # Default 6.0h
        r1 = self._run(dry_run=True)
        by_addr = {r['address']: r for r in r1['results']}
        self.assertEqual(by_addr['t601']['reason'], 'below_threshold')
        self.assertEqual(by_addr['t602']['status'], 'would_close')
        self.assertEqual(by_addr['t603']['reason'], 'below_threshold')

        # Custom --hours 5.5 -> t601 also eligible
        r2 = self._run(dry_run=True, hours=5.5)
        by_addr2 = {r['address']: r for r in r2['results']}
        self.assertEqual(by_addr2['t601']['status'], 'would_close')

        # config.json idle_close_hours = 12 -> t602 excluded
        (self.state_dir / 'config.json').write_text(
            json.dumps({'idle_close_hours': 12}),
            encoding='utf-8',
        )
        r3 = self._run(dry_run=True)
        by_addr3 = {r['address']: r for r in r3['results']}
        self.assertEqual(by_addr3['t602']['reason'], 'below_threshold')

        # Invalid hours / config rejected
        for bad in (True, False, 0, -1, float('nan'), float('inf'), '6'):
            with self.assertRaises(ValueError):
                self._run(dry_run=True, hours=bad)
        (self.state_dir / 'config.json').write_text(
            json.dumps({'idle_close_hours': False}),
            encoding='utf-8',
        )
        with self.assertRaises(ValueError):
            self._run(dry_run=True)

        # Screen hash change within threshold excludes as recent_screen_activity & dry-run does not mutate state file
        (self.state_dir / 'config.json').write_text(json.dumps({'idle_close_hours': 6}), encoding='utf-8')
        act_file = self.state_dir / idle.ACTIVITY_STATE_FILENAME
        act_before = {
            't602': {
                'hash': 'old-different-hash',
                'changed_at': None,
                'seen_at': NOW_TS - 3600.0,
            }
        }
        act_file.write_text(json.dumps(act_before), encoding='utf-8')
        r4 = self._run(dry_run=True)
        by_addr4 = {r['address']: r for r in r4['results']}
        self.assertEqual(by_addr4['t602']['reason'], 'recent_screen_activity')
        # Dry-run MUST NOT modify idle-session-activity.json
        self.assertEqual(json.loads(act_file.read_text(encoding='utf-8')), act_before)

    # 8. Reporting rules (0 closed -> silent, >=1 closed -> 1 line + memory/swap, dry-run zero side effects, CLI subprocess)
    def test_reporting_silence_single_line_and_cli_integration(self):
        c1 = '99999999-9999-4999-8999-999999999991'
        self._create_agy_brain(c1)

        # 8a. 0 closed (apply=True) -> inbox-log untouched, no hc send
        inbox_before = self.inbox_log.read_text(encoding='utf-8')
        p_recent = self._make_pane('t701', hours_ago=1.0, fg_pid=9001, fg_argv=['agy', '--conversation', c1])
        self._set_hc_state({
            'ls': [p_recent[0]],
            'get': {'t701': p_recent[1]},
            'read': {'t701': '>\n'},
        })
        r_zero = self._run(dry_run=False, apply=True)
        self.assertEqual(r_zero['closed_count'], 0)
        self.assertFalse(r_zero['inbox_log_written'])
        self.assertEqual(self.inbox_log.read_text(encoding='utf-8'), inbox_before)
        self.assertTrue((self.state_dir / idle.LATEST_REPORT_FILENAME).is_file())
        self.assertFalse(any(c and c[0] == 'send' for c in self._hc_calls()))

        # 8b. Dry-run with eligible candidate -> zero side effects
        fresh_state = self.base / 'dry_state'
        fresh_state.mkdir()
        fresh_ledger = fresh_state / 'ledger.md'
        p_old = self._make_pane('t702', hours_ago=9.0, fg_pid=9002, fg_argv=['agy', '--conversation', c1])
        self._set_hc_state({
            'ls': [p_old[0]],
            'get': {'t702': p_old[1]},
            'read': {'t702': '>\n'},
        })
        kills: list[tuple[int, int]] = []
        r_dry = self._run(
            dry_run=True,
            apply=True,  # dry_run MUST override apply!
            state_dir=fresh_state,
            ledger_path=fresh_ledger,
            kill_fn=lambda pid, sig: kills.append((pid, sig)),
        )
        self.assertTrue(r_dry['dry_run'])
        self.assertFalse(r_dry['apply'])
        self.assertEqual(r_dry['would_close_count'], 1)
        self.assertEqual(r_dry['closed_count'], 0)
        self.assertEqual(kills, [])
        self.assertFalse(fresh_ledger.exists())
        self.assertFalse((fresh_state / idle.LATEST_REPORT_FILENAME).exists())
        self.assertFalse((fresh_state / idle.ACTIVITY_STATE_FILENAME).exists())
        self.assertEqual(self.inbox_log.read_text(encoding='utf-8'), inbox_before)

        # 8c. Apply with 1 closed -> exactly 1 line appended with swap & memory free numbers
        mp_fresh, sysctl_fresh = _make_fake_memory_bins(
            self.base / 'fresh_mem',
            free_pcts=[75, 79],
            swap_used_mbs=[20480.0, 18432.0],
        )
        r_apply = self._run(
            dry_run=False,
            apply=True,
            state_dir=fresh_state,
            ledger_path=fresh_ledger,
            memory_pressure_bin=mp_fresh,
            sysctl_bin=sysctl_fresh,
            kill_fn=lambda pid, sig: kills.append((pid, sig)),
        )
        self.assertEqual(r_apply['closed_count'], 1)
        self.assertTrue(r_apply['inbox_log_written'])
        inbox_after_lines = self.inbox_log.read_text(encoding='utf-8').splitlines()
        self.assertEqual(len(inbox_after_lines), len(inbox_before.splitlines()) + 1)
        appended = inbox_after_lines[-1]
        self.assertIn('t550 작업폴더 관리 총괄', appended)
        self.assertIn('유휴 에이전트 자동 정리 1건 완료', appended)
        self.assertIn('swap 20.00→18.00 GB, 회수 +2.00 GB', appended)
        self.assertIn('메모리 여유 75%→79%, +5.12 GB', appended)
        self.assertIn(f'장부: {fresh_ledger}', appended)
        self.assertFalse(any(c and c[0] == 'send' for c in self._hc_calls()))

        # 8d. CLI in-process main() + subprocess integration test
        with mock.patch.object(
            idle,
            'run_close_idle_sessions',
            return_value={'ok': True, 'dry_run': True, 'closed_count': 0, 'results': []},
        ) as patched:
            buf = io.StringIO()
            with mock.patch('sys.stdout', buf):
                rc = k.main([
                    'close-idle-sessions',
                    '--dry-run',
                    '--apply',
                    '--hours', '8',
                    '--state-dir', str(fresh_state),
                    '--ledger', str(fresh_ledger),
                    '--inbox-log', str(self.inbox_log),
                    '--roles-json', str(self.roles_json),
                    '--agents-md', str(self.agents_md),
                    '--view-json', str(self.view_json),
                    '--no-inbox-log',
                ])
            self.assertEqual(rc, 0)
            patched.assert_called_once()
            call_kw = patched.call_args.kwargs
            self.assertTrue(call_kw['dry_run'])
            self.assertFalse(call_kw['apply'])
            self.assertEqual(call_kw['hours'], 8.0)
            self.assertTrue(call_kw['no_inbox_log'])

        # Real CLI subprocess: invalid --hours rejected with exit code 1
        proc_bad = subprocess.run(
            [
                sys.executable,
                str(KEEPER_SCRIPT),
                'close-idle-sessions',
                '--dry-run',
                '--hours', '0',
                '--state-dir', str(fresh_state),
                '--roles-json', str(self.roles_json),
                '--agents-md', str(self.agents_md),
                '--view-json', str(self.view_json),
            ],
            cwd=str(REPO_ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.assertEqual(proc_bad.returncode, 1)
        self.assertIn('invalid hours', proc_bad.stderr)

        # Real CLI subprocess: end-to-end dry-run via stubbed hc/ps/lsof/memory_pressure/sysctl
        runner_code = f"""
import sys
sys.path.insert(0, {str(KEEPER_DIR)!r})
import keeper as k
import idle_sessions as idle
orig = idle.run_close_idle_sessions
def wrapped(**kw):
    kw.update(
        now={NOW_TS!r},
        home={str(self.home)!r},
        hc_bin={self.hc_bin!r},
        ps_bin={self.ps_bin!r},
        lsof_bin={self.lsof_bin!r},
        memory_pressure_bin={self.mp_bin!r},
        sysctl_bin={self.sysctl_bin!r},
    )
    return orig(**kw)
idle.run_close_idle_sessions = wrapped
sys.exit(k.main([
    'close-idle-sessions',
    '--dry-run',
    '--state-dir', {str(fresh_state)!r},
    '--roles-json', {str(self.roles_json)!r},
    '--agents-md', {str(self.agents_md)!r},
    '--view-json', {str(self.view_json)!r},
]))
"""
        proc_ok = subprocess.run(
            [sys.executable, '-c', runner_code],
            cwd=str(REPO_ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.assertEqual(proc_ok.returncode, 0, proc_ok.stderr)
        cli_out = json.loads(proc_ok.stdout)
        self.assertTrue(cli_out['ok'])
        self.assertTrue(cli_out['dry_run'])
        self.assertEqual(cli_out['would_close_count'], 1)

    def test_recheck_changed_aborts_before_ledger_and_kill(self):
        c1 = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'
        self._create_agy_brain(c1)
        ls_e, get_first = self._make_pane('t801', hours_ago=8.0, fg_pid=9101, fg_argv=['agy', '--conversation', c1])
        _, get_second = self._make_pane('t801', hours_ago=8.0, status_state='working', fg_pid=9101, fg_argv=['agy', '--conversation', c1])
        self._set_hc_state({
            'ls': [ls_e],
            'get': {'t801': get_first},
            'get_seq': {'t801': [get_first, get_second]},
            'read': {'t801': '>\n'},
        })
        kills: list[tuple[int, int]] = []
        report = self._run(
            dry_run=False,
            apply=True,
            kill_fn=lambda pid, sig: kills.append((pid, sig)),
        )
        self.assertEqual(report['closed_count'], 0)
        self.assertEqual(report['results'][0]['reason'], 'recheck_changed')
        self.assertEqual(kills, [])
        self.assertFalse(self.ledger.exists())

    # 9. P2 #1: Claude corrupt/mismatched session JSON + glob injection + path separator rejected
    def test_claude_corrupt_session_and_glob_injection_rejected(self):
        real_uuid = 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbb1'
        proj_file = self.home / '.claude' / 'projects' / 'projA' / f'{real_uuid}.jsonl'
        proj_file.parent.mkdir(parents=True, exist_ok=True)
        proj_file.write_text('{}\n', encoding='utf-8')
        old_ts = NOW_TS - 8 * 3600.0
        os.utime(proj_file, (old_ts, old_ts))

        cs_dir = self.home / '.claude' / 'sessions'
        cs_dir.mkdir(parents=True, exist_ok=True)
        # Corrupt JSON on disk -> claude_session is None while session_file.is_file() is True
        (cs_dir / '11001.json').write_text('{corrupt json', encoding='utf-8')
        # Valid JSON with null sessionId -> must NOT bypass verification
        (cs_dir / '11002.json').write_text(
            json.dumps({'pid': 11002, 'sessionId': None, 'status': 'idle'}),
            encoding='utf-8',
        )
        # Corrupt JSON on disk, but argv gives exact real UUID present in projects_dir -> legitimately verified
        (cs_dir / '11005.json').write_text('{corrupt json', encoding='utf-8')

        panes = [
            self._make_pane('t911', app='claude-code', fg_pid=11001, fg_argv=['claude', '--resume', '*']),
            self._make_pane('t912', app='claude-code', fg_pid=11002, fg_argv=['claude', '--resume', '?*']),
            self._make_pane('t913', app='claude-code', fg_pid=11003, fg_argv=['claude', '--resume', '../evil']),
            self._make_pane('t914', app='claude-code', fg_pid=11004, fg_argv=['claude', '--resume', r'a\b']),
            self._make_pane('t915', app='claude-code', fg_pid=11005, fg_argv=['claude', '--resume', real_uuid]),
        ]
        self._set_hc_state({
            'ls': [p[0] for p in panes],
            'get': {p[0]['address']: p[1] for p in panes},
            'read': {p[0]['address']: '❯\xa0\n' for p in panes},
        })

        report = self._run(dry_run=True)
        by_addr = {r['address']: r for r in report['results']}
        self.assertEqual(by_addr['t911']['reason'], 'no_resume_id')
        self.assertEqual(by_addr['t912']['reason'], 'no_resume_id')
        self.assertEqual(by_addr['t913']['reason'], 'no_resume_id')
        self.assertEqual(by_addr['t914']['reason'], 'no_resume_id')
        self.assertEqual(by_addr['t915']['status'], 'would_close')
        self.assertEqual(by_addr['t915']['resume_id'], real_uuid)

        # Direct call with mismatched sessionId in claude_session dict vs argv must not trust session_file
        (cs_dir / '11006.json').write_text(
            json.dumps({'pid': 11006, 'sessionId': 'other-id', 'status': 'idle'}),
            encoding='utf-8',
        )
        res_mismatch = idle.resolve_resume_info(
            app='claude-code',
            info={'foreground': {'argv': ['claude', '--resume', 'missing-id']}, 'argv': []},
            fg_pid=11006,
            cwd='/tmp',
            home=self.home,
            lsof_bin=self.lsof_bin,
            claude_session={'pid': 11006, 'sessionId': None},
        )
        self.assertIsNone(res_mismatch)

    # 10. Claude lsof_project_jsonl fallback & multiple .jsonl ambiguous rejection
    def test_claude_lsof_project_jsonl_fallback_and_ambiguous_rejected(self):
        u1 = 'cccccccc-cccc-4ccc-8ccc-ccccccccccc1'
        u2 = 'cccccccc-cccc-4ccc-8ccc-ccccccccccc2'
        p1 = self.home / '.claude' / 'projects' / 'projA' / f'{u1}.jsonl'
        p2 = self.home / '.claude' / 'projects' / 'projA' / f'{u2}.jsonl'
        p1.parent.mkdir(parents=True, exist_ok=True)
        p1.write_text('{}\n', encoding='utf-8')
        p2.write_text('{}\n', encoding='utf-8')

        panes = [
            self._make_pane('t921', app='claude-code', fg_pid=12001, fg_argv=['claude']),
            self._make_pane('t922', app='claude-code', fg_pid=12002, fg_argv=['claude']),
        ]
        self._set_hc_state({
            'ls': [p[0] for p in panes],
            'get': {p[0]['address']: p[1] for p in panes},
            'read': {p[0]['address']: '❯\xa0\n' for p in panes},
        })
        lsof_bin = _make_fake_lsof(
            self.base,
            {
                12001: [str(p1)],
                12002: [str(p1), str(p2)],
            },
        )
        report = self._run(dry_run=True, lsof_bin=lsof_bin)
        by_addr = {r['address']: r for r in report['results']}
        self.assertEqual(by_addr['t921']['status'], 'would_close')
        self.assertEqual(by_addr['t921']['resume_source'], 'lsof_project_jsonl')
        self.assertEqual(by_addr['t921']['resume_id'], u1)
        self.assertEqual(by_addr['t922']['reason'], 'no_resume_id')
        self.assertEqual([x['address'] for x in report['skipped_no_id']], ['t922'])

    # 11. AGY lsof_brain single UUID fallback & multiple presence / conversations.db ambiguous rejection
    def test_agy_lsof_brain_fallback_and_ambiguous_presence_or_db_rejected(self):
        u1 = 'dddddddd-dddd-4ddd-8ddd-ddddddddddd1'
        u2 = 'dddddddd-dddd-4ddd-8ddd-ddddddddddd2'
        self._create_agy_brain(u1)
        self._create_agy_brain(u2)
        old_ts = NOW_TS - 8 * 3600.0
        for uid in (u1, u2):
            db = self.home / '.gemini' / 'antigravity-cli' / 'conversations' / f'{uid}.db'
            db.parent.mkdir(parents=True, exist_ok=True)
            db.write_bytes(b'sqlite')
            os.utime(db, (old_ts, old_ts))

        panes = [
            self._make_pane('t931', app='antigravity', fg_pid=13001, fg_argv=['agy']),
            self._make_pane('t932', app='antigravity', fg_pid=13002, fg_argv=['agy']),
            self._make_pane('t933', app='antigravity', fg_pid=13003, fg_argv=['agy']),
        ]
        self._set_hc_state({
            'ls': [p[0] for p in panes],
            'get': {p[0]['address']: p[1] for p in panes},
            'read': {p[0]['address']: '>\n' for p in panes},
        })
        lsof_bin = _make_fake_lsof(
            self.base,
            {
                13001: [f'{self.home}/.gemini/antigravity-cli/brain/{u1}/notes.md'],
                13002: [
                    f'{self.home}/.gemini/antigravity-cli/presence/{u1}.lock',
                    f'{self.home}/.gemini/antigravity-cli/presence/{u2}.lock',
                    f'{self.home}/.gemini/antigravity-cli/conversations/{u1}.db',
                ],
                13003: [
                    f'{self.home}/.gemini/antigravity-cli/conversations/{u1}.db',
                    f'{self.home}/.gemini/antigravity-cli/conversations/{u2}.db',
                    f'{self.home}/.gemini/antigravity-cli/brain/{u1}',
                ],
            },
        )
        report = self._run(dry_run=True, lsof_bin=lsof_bin)
        by_addr = {r['address']: r for r in report['results']}
        self.assertEqual(by_addr['t931']['status'], 'would_close')
        self.assertEqual(by_addr['t931']['resume_source'], 'lsof_brain')
        self.assertEqual(by_addr['t931']['resume_id'], u1)
        self.assertEqual(by_addr['t932']['reason'], 'no_resume_id')
        self.assertEqual(by_addr['t933']['reason'], 'no_resume_id')

    # 12. P2 #3: Codex argv multiple rollout match ambiguous rejection & path separator rejection
    def test_codex_argv_ambiguous_rollout_and_path_separator_rejected(self):
        sdir = self.home / '.codex' / 'sessions' / '2026' / '12' / '05'
        sdir.mkdir(parents=True, exist_ok=True)
        old_ts = NOW_TS - 8 * 3600.0
        f1 = sdir / 'rollout-2026-12-05T01-00-00-sharedtag-1.jsonl'
        f2 = sdir / 'rollout-2026-12-05T02-00-00-sharedtag-2.jsonl'
        for f in (f1, f2):
            f.write_text('{}\n', encoding='utf-8')
            os.utime(f, (old_ts, old_ts))

        panes = [
            self._make_pane('t941', app='codex', fg_pid=14001, fg_argv=['codex', 'resume', 'sharedtag']),
            self._make_pane('t942', app='codex', fg_pid=14002, fg_argv=['codex', 'resume', 'sharedtag-1']),
            self._make_pane('t943', app='codex', fg_pid=14003, fg_argv=['codex', 'resume', str(f1)]),
            self._make_pane('t944', app='codex', fg_pid=14004, fg_argv=['codex', 'resume', r'a\b']),
        ]
        self._set_hc_state({
            'ls': [p[0] for p in panes],
            'get': {p[0]['address']: p[1] for p in panes},
            'read': {p[0]['address']: '>\n' for p in panes},
        })
        report = self._run(dry_run=True)
        by_addr = {r['address']: r for r in report['results']}
        self.assertEqual(by_addr['t941']['reason'], 'no_resume_id')
        self.assertEqual(by_addr['t942']['status'], 'would_close')
        self.assertEqual(by_addr['t942']['resume_id'], 'sharedtag-1')
        self.assertEqual(by_addr['t943']['reason'], 'no_resume_id')
        self.assertEqual(by_addr['t944']['reason'], 'no_resume_id')

    # 13. P2 #2 & P3 #2: Pre-close recheck TOCTOU (status_ms / app / root_pid / view.json tab switch & corruption)
    def test_recheck_toctou_status_ms_app_root_pid_and_view_json_tab_switch(self):
        c1 = 'eeeeeeee-eeee-4eee-8eee-eeeeeeeeeee1'
        c2 = 'eeeeeeee-eeee-4eee-8eee-eeeeeeeeeee2'
        c3 = 'eeeeeeee-eeee-4eee-8eee-eeeeeeeeeee3'
        c4 = 'eeeeeeee-eeee-4eee-8eee-eeeeeeeeeee4'
        c5 = 'eeeeeeee-eeee-4eee-8eee-eeeeeeeeeee5'
        for cid in (c1, c2, c3, c4, c5):
            self._create_agy_brain(cid)

        ls1, g1_first = self._make_pane('t951', hours_ago=8.0, root_pid=1501, fg_pid=1511, fg_argv=['agy', '--conversation', c1])
        _, g1_second = self._make_pane('t951', hours_ago=1.0, root_pid=1501, fg_pid=1511, fg_argv=['agy', '--conversation', c1])

        ls2, g2_first = self._make_pane('t952', app='antigravity', hours_ago=8.0, root_pid=1502, fg_pid=1512, fg_argv=['agy', '--conversation', c2])
        _, g2_second = self._make_pane('t952', app='claude-code', hours_ago=8.0, root_pid=1502, fg_pid=1512, fg_argv=['agy', '--conversation', c2])

        ls3, g3_first = self._make_pane('t953', hours_ago=8.0, root_pid=1503, fg_pid=1513, fg_argv=['agy', '--conversation', c3])
        _, g3_second = self._make_pane('t953', hours_ago=8.0, root_pid=1599, fg_pid=1513, fg_argv=['agy', '--conversation', c3])

        self._set_hc_state({
            'ls': [ls1, ls2, ls3],
            'get': {'t951': g1_first, 't952': g2_first, 't953': g3_first},
            'get_seq': {
                't951': [g1_first, g1_second],
                't952': [g2_first, g2_second],
                't953': [g3_first, g3_second],
            },
            'read': {'t951': '>\n', 't952': '>\n', 't953': '>\n'},
        })
        kills: list[tuple[int, int]] = []
        report = self._run(
            dry_run=False,
            apply=True,
            kill_fn=lambda pid, sig: kills.append((pid, sig)),
        )
        by_addr = {r['address']: r for r in report['results']}
        self.assertEqual(by_addr['t951']['reason'], 'recheck_changed')
        self.assertEqual(by_addr['t952']['reason'], 'recheck_changed')
        self.assertEqual(by_addr['t953']['reason'], 'recheck_changed')
        self.assertEqual(report['closed_count'], 0)
        self.assertEqual(kills, [])
        self.assertFalse(self.ledger.exists())

        # view.json switches active tab to target pane's tab right before close
        ls4, g4 = self._make_pane('t954', hours_ago=8.0, root_pid=1504, fg_pid=1514, tab='tb_other', fg_argv=['agy', '--conversation', c4])
        self._set_hc_state({
            'ls': [ls4],
            'get': {'t954': g4},
            'read': {'t954': '>\n'},
        })
        orig_hc_get = idle._hc_get
        get_calls = {'n': 0}

        def switching_hc_get(hc_bin, addr):
            get_calls['n'] += 1
            if addr == 't954' and get_calls['n'] == 2:
                self.view_json.write_text(
                    json.dumps({'active': 'sp_active', 'spaces': {'sp_active': 'tb_other'}}),
                    encoding='utf-8',
                )
            return orig_hc_get(hc_bin, addr)

        with mock.patch.object(idle, '_hc_get', side_effect=switching_hc_get):
            r_tab = self._run(
                dry_run=False,
                apply=True,
                kill_fn=lambda pid, sig: kills.append((pid, sig)),
            )
        self.assertEqual(r_tab['closed_count'], 0)
        self.assertEqual(r_tab['results'][0]['reason'], 'selected_tab')
        self.assertEqual(kills, [])
        self.assertFalse(self.ledger.exists())

        # Corrupt view.json during pre-close recheck must fail closed
        self.view_json.write_text(
            json.dumps({'active': 'sp_active', 'spaces': {'sp_active': 'tb_selected'}}),
            encoding='utf-8',
        )
        ls5, g5 = self._make_pane('t955', hours_ago=8.0, root_pid=1505, fg_pid=1515, tab='tb_other', fg_argv=['agy', '--conversation', c5])
        self._set_hc_state({
            'ls': [ls5],
            'get': {'t955': g5},
            'read': {'t955': '>\n'},
        })
        get_calls_corrupt = {'n': 0}

        def corrupting_hc_get(hc_bin, addr):
            get_calls_corrupt['n'] += 1
            if addr == 't955' and get_calls_corrupt['n'] == 2:
                self.view_json.write_text('{broken view', encoding='utf-8')
            return orig_hc_get(hc_bin, addr)

        with mock.patch.object(idle, '_hc_get', side_effect=corrupting_hc_get):
            r_corrupt = self._run(
                dry_run=False,
                apply=True,
                kill_fn=lambda pid, sig: kills.append((pid, sig)),
            )
        self.assertEqual(r_corrupt['closed_count'], 0)
        self.assertEqual(r_corrupt['results'][0]['reason'], 'recheck_view_failed')
        self.assertEqual(kills, [])
        self.assertFalse(self.ledger.exists())

    # 14. P3 #1: kill_pane_no_shell skips missing herdr.tab and shell fg_argv[0]
    def test_kill_pane_no_shell_missing_tab_and_fg_shell_skipped(self):
        c1 = 'ffffffff-ffff-4fff-8fff-fffffffffff1'
        c2 = 'ffffffff-ffff-4fff-8fff-fffffffffff2'
        c3 = 'ffffffff-ffff-4fff-8fff-fffffffffff3'
        for cid in (c1, c2, c3):
            self._create_agy_brain(cid)

        # Missing herdr.tab on sole-agent pane
        ls1, g1 = self._make_pane(
            't961',
            root_pid=1601,
            fg_pid=1601,
            root_argv=['agy', '--conversation', c1],
            fg_argv=['agy', '--conversation', c1],
            tab='',
        )
        g1['labels'].pop('herdr.tab', None)

        # Two panes in same tab, but t962 has fg_argv[0] == '/bin/zsh' (shell!)
        ls2, g2 = self._make_pane(
            't962',
            root_pid=1602,
            fg_pid=1602,
            root_argv=['/bin/zsh', '-l'],
            fg_argv=['/bin/zsh', '-l'],
            tab='tb_shared',
        )
        ls3, g3 = self._make_pane(
            't963',
            root_pid=1603,
            fg_pid=1603,
            root_argv=['agy', '--conversation', c3],
            fg_argv=['agy', '--conversation', c3],
            tab='tb_shared',
        )

        self._set_hc_state({
            'ls': [ls1, ls2, ls3],
            'get': {'t961': g1, 't962': g2, 't963': g3},
            'read': {'t961': '>\n', 't962': '>\n', 't963': '>\n'},
        })
        lsof_bin = _make_fake_lsof(
            self.base,
            {
                1602: [f'{self.home}/.gemini/antigravity-cli/presence/{c2}.lock'],
            },
        )
        report = self._run(dry_run=False, apply=True, lsof_bin=lsof_bin)
        by_addr = {r['address']: r for r in report['results']}
        self.assertEqual(by_addr['t961']['reason'], 'sole_pane_no_shell')
        self.assertEqual(by_addr['t962']['reason'], 'fg_is_shell')
        # t963 is still in tb_shared with live t962 -> eligible and closed
        self.assertEqual(by_addr['t963']['status'], 'closed')
        self.assertEqual(by_addr['t963']['close_mode'], 'kill_pane_no_shell')
        kill_cmds = [c for c in self._hc_calls() if c and c[0] == 'kill']
        self.assertEqual(kill_cmds, [['kill', 't963']])

    # 15. AGY default empty placeholder -> no_resume_id (not unsent_draft); pasted draft -> unsent_draft
    def test_agy_empty_placeholder_vs_pasted_draft(self):
        c_ok = '12121212-1212-4121-8121-121212121212'
        self._create_agy_brain(c_ok)
        claude_id = '12121212-1212-4121-8121-121212121213'
        cp = self.home / '.claude' / 'projects' / 'projA' / f'{claude_id}.jsonl'
        cp.parent.mkdir(parents=True, exist_ok=True)
        cp.write_text('{}\n', encoding='utf-8')

        panes = [
            # 0-turn AGY idle pane with default placeholder & no resume ID -> skipped as no_resume_id
            self._make_pane('t971', app='antigravity', status_state='idle', fg_pid=17001, fg_argv=['agy']),
            # AGY pane with real pasted text draft -> protected as unsent_draft
            self._make_pane('t972', app='antigravity', status_state='done', fg_pid=17002, fg_argv=['agy', '--conversation', c_ok]),
            # AGY pane with extra user text appended to placeholder -> protected as unsent_draft
            self._make_pane('t973', app='antigravity', status_state='done', fg_pid=17003, fg_argv=['agy', '--conversation', c_ok]),
            # Non-AGY pane with same placeholder text -> protected as unsent_draft
            self._make_pane('t974', app='claude-code', status_state='done', fg_pid=17004, fg_argv=['claude', '--resume', claude_id]),
        ]
        self._set_hc_state({
            'ls': [p[0] for p in panes],
            'get': {p[0]['address']: p[1] for p in panes},
            'read': {
                't971': '> Auto mode: edits & safe commands auto-approved (shift+tab to cycle)\n',
                't972': '> [Pasted text #1 +25 lines]\n',
                't973': '> Auto mode: edits & safe commands auto-approved (shift+tab to cycle) hello\n',
                't974': '> Auto mode: edits & safe commands auto-approved (shift+tab to cycle)\n',
            },
        })
        report = self._run(dry_run=True)
        by_addr = {r['address']: r for r in report['results']}
        self.assertEqual(by_addr['t971']['reason'], 'no_resume_id')
        self.assertEqual([x['address'] for x in report['skipped_no_id']], ['t971'])
        self.assertEqual(by_addr['t972']['reason'], 'unsent_draft')
        self.assertEqual(by_addr['t973']['reason'], 'unsent_draft')
        self.assertEqual(by_addr['t974']['reason'], 'unsent_draft')

    def test_consecutive_apply_ignores_agy_footer_changes_but_protects_body_changes(self):
        conv = '13131313-1313-4131-8131-131313131314'
        self._create_agy_brain(conv)
        panes = [
            self._make_pane(addr, fg_pid=pid, fg_argv=['agy', '--conversation', conv])
            for addr, pid in (('t975', 17005), ('t976', 17006))
        ]
        body = '📌 example │ ⚡ 50%\n📁 example │ 🔀 main │ 📊 +1\n'
        state = {
            'ls': [ls for ls, _ in panes],
            'get': {ls['address']: info for ls, info in panes},
            'read': {'t975': AGY_SCREEN, 't976': body + AGY_SCREEN},
        }
        self._set_hc_state(state)
        kill = mock.Mock()
        first = self._run(dry_run=False, apply=True, now=NOW_TS - 3 * 3600, kill_fn=kill)
        self.assertEqual([r['reason'] for r in first['results']], ['below_threshold'] * 2)
        kill.assert_not_called()
        activity = self.state_dir / idle.ACTIVITY_STATE_FILENAME
        before = json.loads(activity.read_text(encoding='utf-8'))
        self.assertEqual(before['t975']['hash'], _sha256(AGY_CONTENT))
        self.assertEqual(before['t976']['hash'], _sha256(body + AGY_CONTENT))

        state['read']['t975'] = AGY_REFRESHED
        state['read']['t976'] = body.replace('50%', '40%').replace('+1', '+2') + AGY_REFRESHED
        self._set_hc_state(state)
        second = self._run(dry_run=False, apply=True, kill_fn=kill)
        results = {r['address']: r for r in second['results']}
        self.assertEqual(results['t975']['status'], 'closed')
        self.assertEqual(results['t976']['reason'], 'recent_screen_activity')
        kill.assert_called_once_with(17005, signal.SIGTERM)
        after = json.loads(activity.read_text(encoding='utf-8'))
        self.assertNotEqual(before['t976']['hash'], after['t976']['hash'])
        self.assertEqual(after['t976']['changed_at'], NOW_TS)

    # 16. Ledger cell escaping, inbox-log N/A fallback, consecutive --apply screen change protection
    def test_ledger_escaping_inbox_na_fallback_and_consecutive_apply_screen_change(self):
        esc_ledger = self.base / 'escaped_ledger.md'
        idle.append_ledger_entry(
            esc_ledger,
            closed_at_kst='2026-12-06 15:00 KST',
            address='t980',
            agent='antigravity',
            label_where='A | B\nLine2',
            tab_id='tb|1',
            cwd='/tmp/dir|name\r\nx',
            resume_id='id-1',
            close_mode='stop_agent_keep_shell',
            resume_command='cd /tmp && echo "a|b\nc"',
        )
        lines = esc_ledger.read_text(encoding='utf-8').splitlines()
        # Header (4 lines: title, blank, col header, sep) + 1 data row = 5 lines total (no stray newlines!)
        self.assertEqual(len(lines), 5)
        data_row = lines[-1]
        self.assertIn(r'A \| B Line2', data_row)
        self.assertIn(r'tb\|1', data_row)
        self.assertIn(r'/tmp/dir\|name x', data_row)
        self.assertIn(r'echo "a\|b c"', data_row)

        # format_inbox_log_line N/A fallback
        na_line = idle.format_inbox_log_line(
            now_ts=NOW_TS,
            closed_count=2,
            mem_before=None,
            mem_after=None,
            ledger_path=esc_ledger,
        )
        self.assertIn('swap N/A', na_line)
        self.assertIn('메모리 여유 N/A', na_line)

        pct_only_line = idle.format_inbox_log_line(
            now_ts=NOW_TS,
            closed_count=1,
            mem_before={'free_pct': 70.0, 'swap_used_gb': None},
            mem_after={'free_pct': 75.0, 'swap_used_gb': None},
            ledger_path=esc_ledger,
        )
        self.assertIn('swap N/A', pct_only_line)
        self.assertIn('메모리 여유 70%→75%', pct_only_line)

        # Consecutive --apply runs: screen change recorded in idle-session-activity.json protects pane
        c_act = '13131313-1313-4131-8131-131313131313'
        self._create_agy_brain(c_act, mtime_hours_ago=12.0)
        act_state = self.base / 'act_state'
        act_state.mkdir()
        act_ledger = act_state / 'ledger.md'
        # status_ms is 7h before NOW_TS -> at run 1 (NOW_TS - 4h), pane is only 3h idle (below_threshold)
        ls_a, g_a = self._make_pane('t981', hours_ago=7.0, fg_pid=18001, fg_argv=['agy', '--conversation', c_act])
        self._set_hc_state({
            'ls': [ls_a],
            'get': {'t981': g_a},
            'read': {'t981': 'output v1\n>\n'},
        })
        kills: list[tuple[int, int]] = []

        # Run 1 (apply): below threshold -> not closed, but records screen hash v1
        r1 = self._run(
            dry_run=False,
            apply=True,
            now=NOW_TS - 4.0 * 3600.0,
            state_dir=act_state,
            ledger_path=act_ledger,
            kill_fn=lambda pid, sig: kills.append((pid, sig)),
        )
        self.assertEqual(r1['closed_count'], 0)
        self.assertEqual(r1['results'][0]['reason'], 'below_threshold')
        self.assertTrue((act_state / idle.ACTIVITY_STATE_FILENAME).is_file())

        # Screen content changes before Run 2 (at NOW_TS, status_ms is 7h old >= 6h)
        self._set_hc_state({
            'ls': [ls_a],
            'get': {'t981': g_a},
            'read': {'t981': 'output v2 changed\n>\n'},
        })
        r2 = self._run(
            dry_run=False,
            apply=True,
            now=NOW_TS,
            state_dir=act_state,
            ledger_path=act_ledger,
            kill_fn=lambda pid, sig: kills.append((pid, sig)),
        )
        self.assertEqual(r2['closed_count'], 0)
        self.assertEqual(r2['results'][0]['reason'], 'recent_screen_activity')
        self.assertEqual(kills, [])

        # Run 3 (2 hours later, same screen v2): still within 6h of changed_at -> protected
        r3 = self._run(
            dry_run=False,
            apply=True,
            now=NOW_TS + 2.0 * 3600.0,
            state_dir=act_state,
            ledger_path=act_ledger,
            kill_fn=lambda pid, sig: kills.append((pid, sig)),
        )
        self.assertEqual(r3['closed_count'], 0)
        self.assertEqual(r3['results'][0]['reason'], 'recent_screen_activity')
        self.assertEqual(kills, [])

        # Run 4 (6.5 hours after screen change, unchanged screen v2): now eligible and closed
        r4 = self._run(
            dry_run=False,
            apply=True,
            now=NOW_TS + 6.5 * 3600.0,
            state_dir=act_state,
            ledger_path=act_ledger,
            kill_fn=lambda pid, sig: kills.append((pid, sig)),
        )
        self.assertEqual(r4['closed_count'], 1)
        self.assertEqual(r4['results'][0]['status'], 'closed')
        self.assertEqual(kills, [(18001, signal.SIGTERM)])

    def test_personal_space_spaced_korean_voice_linked_and_config_exclusions(self):
        # 1. Pane inside 개인비서 스튜디오 space ID even with neutral cwd/name -> personal_desk
        # 2. Pane with '개인 비서' (spaced) or 'personal-inbox' -> personal_desk
        # 3. Pane linked in ~/.local/share/jarvis-voice/targets.json (personal / roles[*].pane) & enabled -> voice_linked
        # 4. Pane/space excluded via config.json -> config_excluded
        c_space = '81111111-1111-4111-8111-111111111111'
        c_spaced = '82222222-2222-4222-8222-222222222222'
        c_voice1 = '83333333-3333-4333-8333-333333333333'
        c_voice2 = '84444444-4444-4444-8444-444444444444'
        c_cfg_pane = '85555555-5555-4555-8555-555555555555'
        c_cfg_space = '86666666-6666-4666-8666-666666666666'
        for cid in (c_space, c_spaced, c_voice1, c_voice2, c_cfg_pane, c_cfg_space):
            self._create_agy_brain(cid)

        # Create fake jarvis-voice targets.json and enabled under fake home
        jv_dir = self.home / '.local' / 'share' / 'jarvis-voice'
        jv_dir.mkdir(parents=True, exist_ok=True)
        (jv_dir / 'targets.json').write_text(
            json.dumps({
                'lead': 't5y3',
                'personal': 't9a3',
                'roles': {'radar': {'pane': 't9a4', 'label': '레이더'}},
            }),
            encoding='utf-8',
        )
        (jv_dir / 'enabled').write_text('# comment\nt9a3\nt9a4\n', encoding='utf-8')

        cfg_state = self.base / 'state_excl'
        cfg_state.mkdir(parents=True, exist_ok=True)
        (cfg_state / 'config.json').write_text(
            json.dumps({
                'idle_close_exclude_panes': ['t9a5'],
                'idle_close_exclude_spaces': ['sp_custom_protected'],
            }),
            encoding='utf-8',
        )

        ls_1, g_1 = self._make_pane(
            't9a1', app='antigravity', status_state='done', hours_ago=10.0, root_pid=29001, fg_pid=29002,
            fg_argv=['agy', '--conversation', c_space],
            cwd='/tmp/neutral',
            where='neutral / neutral',
        )
        g_1['labels']['herdr.space'] = idle.PERSONAL_DESK_SPACE_ID
        ls_2, g_2 = self._make_pane(
            't9a2', app='antigravity', status_state='done', hours_ago=10.0, root_pid=29003, fg_pid=29004,
            fg_argv=['agy', '--conversation', c_spaced],
            cwd='/tmp/neutral',
            ovis_pane='스마트 글래스 개인 비서',
            where='other / tab',
        )
        ls_3, g_3 = self._make_pane(
            't9a3', app='antigravity', status_state='done', hours_ago=10.0, root_pid=29005, fg_pid=29006,
            fg_argv=['agy', '--conversation', c_voice1],
            cwd='/tmp/neutral',
            where='other / voice',
        )
        ls_4, g_4 = self._make_pane(
            't9a4', app='antigravity', status_state='done', hours_ago=10.0, root_pid=29007, fg_pid=29008,
            fg_argv=['agy', '--conversation', c_voice2],
            cwd='/tmp/neutral',
            where='other / radar',
        )
        ls_5, g_5 = self._make_pane(
            't9a5', app='antigravity', status_state='done', hours_ago=10.0, root_pid=29009, fg_pid=29010,
            fg_argv=['agy', '--conversation', c_cfg_pane],
            cwd='/tmp/neutral',
            where='other / pinned',
        )
        ls_6, g_6 = self._make_pane(
            't9a6', app='antigravity', status_state='done', hours_ago=10.0, root_pid=29011, fg_pid=29012,
            fg_argv=['agy', '--conversation', c_cfg_space],
            cwd='/tmp/neutral',
            where='other / space',
        )
        g_6['labels']['herdr.space'] = 'sp_custom_protected'
        self._set_hc_state({
            'ls': [ls_1, ls_2, ls_3, ls_4, ls_5, ls_6],
            'get': {'t9a1': g_1, 't9a2': g_2, 't9a3': g_3, 't9a4': g_4, 't9a5': g_5, 't9a6': g_6},
            'read': {a: 'done\n>\n' for a in ('t9a1', 't9a2', 't9a3', 't9a4', 't9a5', 't9a6')},
        })

        kills: list[tuple[int, int]] = []
        res = self._run(
            dry_run=False,
            apply=True,
            state_dir=cfg_state,
            kill_fn=lambda pid, sig: kills.append((pid, sig)),
        )
        self.assertEqual(res['closed_count'], 0)
        self.assertEqual(kills, [])
        reasons = {r['address']: r['reason'] for r in res['results']}
        self.assertEqual(reasons['t9a1'], 'personal_desk')
        self.assertEqual(reasons['t9a2'], 'personal_desk')
        self.assertEqual(reasons['t9a3'], 'voice_linked')
        self.assertEqual(reasons['t9a4'], 'voice_linked')
        self.assertEqual(reasons['t9a5'], 'config_excluded')
        self.assertEqual(reasons['t9a6'], 'config_excluded')

        # Corrupt targets.json must fail-closed
        (jv_dir / 'targets.json').write_text('{broken json', encoding='utf-8')
        with self.assertRaises(RuntimeError):
            self._run(dry_run=True, state_dir=cfg_state)


if __name__ == '__main__':
    unittest.main()
