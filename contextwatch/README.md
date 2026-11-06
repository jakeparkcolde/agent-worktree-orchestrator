# Context watch

`python3 contextwatch/context_watch.py --dry-run` reads visible terminal status lines without writes. `--apply` updates `dashboard/status/context.md`; it never sends keys or messages. Codex context is shown on the dashboard and memo only: **do not install a Codex hook** because its trust prompt can block unattended workers. The 10-minute plist is a draft pointing to the primary checkout and is not loaded; it works after integration.

Claude's statusline passes its JSON to `claude_capture.py`, and its UserPromptSubmit hook reads the session cache with `prompt_hook.py`. Cache is accepted for 30 minutes; stale or missing data produces no prompt. A first 90% notice marks both thresholds; each session/threshold is notified once per local date. The hook runs only on user prompt submission, not during a turn.

The Claude-only scripts are installed to `~/.local/share/context-watch/`. Preserve the existing statusline, capture.sh and all other hooks. Back up Claude settings before adding the Claude UserPromptSubmit entry. Do not change `~/.codex/hooks.json`.
