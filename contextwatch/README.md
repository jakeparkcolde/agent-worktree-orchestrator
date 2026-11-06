# Context watch

Inspect with `python3 contextwatch/context_watch.py --dry-run` (also the default). `--apply` sends notifications and writes `~/.local/state/context-watch/state.json`; never use it until approved and reviewed. The included plist is a draft only and points to the primary checkout after integration; it will not work until merged. It is not loaded.

The command reads only visible screens, recognizes explicit Claude CW and Codex Context used indicators, and skips blocked sessions. It deduplicates by actual Claude session ID or Codex open rollout, date and threshold; unidentified and remote sessions are skipped and does not guess a Codex worker's owner if no parent or `board.parent` label exists. A failed parent notification is reported in the summary; it is not automatically retried after the worker notice succeeds. An unknown/missing indicator produces no percentage.
