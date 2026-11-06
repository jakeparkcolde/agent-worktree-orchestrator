# Context watch

`python3 contextwatch/context_watch.py --dry-run` reads visible terminal status lines only, with no writes. `--apply` updates `dashboard/status/context.md` and Codex session caches, never sends keys or messages. The 10-minute plist is a draft pointing to the primary checkout and is not loaded. It works after integration.

Claude's statusline passes its JSON to `claude_capture.py`, and its UserPromptSubmit hook reads the session cache with `prompt_hook.py`. The Codex UserPromptSubmit hook records its own session-to-terminal binding; the scanner uses that binding to cache the visible percentage. Until that session next submits a prompt and a scan runs, it has no reliable binding or cache. A binding uses terminal creation time, and remote panes are not mapped. Cache is accepted for 30 minutes; stale or missing data causes no prompt. A first 90% notice marks both thresholds; each session/threshold is notified once per local date. Hooks run only on user prompt submission, not in the middle of a turn.

Install the two hook scripts to `~/.local/share/context-watch/`, back up and append (never replace) the UserPromptSubmit hooks, and preserve the existing statusline and capture.sh. `claude_capture.py` receives the statusline JSON through stdin. Hooks are invoked by `/usr/bin/python3`, and are kept independent of the temporary worktree.
