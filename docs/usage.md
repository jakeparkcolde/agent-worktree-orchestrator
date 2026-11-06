# Usage

## Configuration

Copy `projects.example.yaml` to `projects.yaml` and use absolute repository
paths. `AWO_PROJECTS_FILE` selects a different registry. Existing flat v0.1
entries remain valid. Optional flat fields are `active_hours: 24`,
`recent_hours: 72`, and `stale_hours: 168`; configured protection cannot be
reduced below 24/72 hours. A reviewed completed-task cleanup may replace the
time gate, but not the other protections. `max_worktrees` includes the primary checkout.

## Inspect and start

On Studio, the Claude lead and Codex workers use Herdr, with Antigravity final
review. Create or adopt the task worktree using `python3 <AWO-primary>/keeper/keeper.py`
with the lead, task and end date, then start the worker via `hc run --cwd <path>`
using `codex --no-daemon`; confirm the worktree, session and started turn
separately. Do not automatically send input to another pane. See `AGENTS.md`.

The `awo start` examples in the following Orca section do not dispatch a Herdr
worker and do not describe Herdr session state.

The `awo start` line in this example applies when using Orca.

```bash
./bin/awo doctor
./bin/awo status myapp
./bin/awo audit myapp
./bin/awo audit myapp --json
./bin/awo start myapp task-name codex "Goal..."
```

Audit reports topology, patch and final-tree evidence separately. Discovery
records local metadata in the Git common directory, including worktrees created
outside AWO. Audit/watch use the configured local ref and do not fetch; cleanup
checks local `refs/heads/main` without an origin fetch. Unknown age starts at first observation. Old commits do not bypass
new-worktree protection. Orca detection is a path-based inference.

Reuse an existing worktree when continuing the same goal. `start` still uses
the existing Orca integration; AWO does not automatically detect matching goals.

## When using Orca: independent worker dispatch and reuse

Keep the coordinator in its primary checkout context. In this Orca workflow,
implementation runs in a separate Orca worker terminal for the selected worktree; creating a folder
does not by itself start a task. Supply a concrete goal as shown above.

To select an existing same-goal worktree:

```bash
./bin/awo start myapp fix-login codex "Continue the login regression fix." \
  --worktree /absolute/path/to/task-worktree
```

Reuse preserves the branch and edits. With no terminals, AWO creates the
selected Codex/Claude worker. Public terminal metadata cannot prove that an
unknown terminal is an idle shell, so existing unknown terminals block dispatch
by default. If you know no worker is running there, explicitly acknowledge that
with `--new-session`:

```bash
./bin/awo start myapp fix-login codex "Continue the login regression fix." \
  --worktree /absolute/path/to/task-worktree --new-session
```

`--new-session` requires `--worktree`; it permits an additional terminal only
when no agent is positively identified. A detected agent or a truncated terminal
listing still blocks dispatch. Existing sessions receive no prompt and are not
stopped or changed. Do not use this acknowledgment without knowing their role.

The JSON `awo_dispatch` receipt distinguishes verified session identity from
execution progress. `session_confirmed` and `idle` exit 0; `unverified` and
`existing_terminal` exit 3.
A ready session does not establish that a task turn has started. If verification is incomplete, preserve the worktree and inspect Orca
before retrying. Never move the coordinator into that directory and implement
as an automatic fallback. AWO does not monitor progress in the background.

## Finish

```bash
./bin/awo finish /absolute/path/to/task-worktree
```

The existing finish report checks Git status, base movement, unique commits,
upstream state and filename risk hints. Run project validation yourself. Finish
uses `origin/HEAD`, falling back to `origin/main`; use audit for the configured
project base. Neither command creates or merges a PR.

## Cleanup

Preview all worktrees or select one:

```bash
./bin/awo cleanup myapp
./bin/awo cleanup myapp --worktree /absolute/path/to/task-worktree
```

After testing and independent review, confirm the exact completed task and
processes, then apply to one selected worktree or explicitly select all candidates:

```bash
./bin/awo cleanup myapp --worktree /absolute/path/to/task-worktree --apply --reviewed-cleanup --processes-checked
./bin/awo cleanup myapp --all-safe --apply --reviewed-cleanup --processes-checked
```

Bare `cleanup myapp --apply` is refused. Both flags are caller confirmations;
for `--all-safe`, confirm independent review for every selected completed task.
Apply requires one matching completed task with current executed validation and
rechecks identity, local-main HEAD containment, unique patches, final tree,
sessions and processes. A `REVIEW_REQUIRED` preview is a Git candidate, not a
complete safety verdict. Review confirmation is not automatic proof; process
checks cannot prevent later activity. Preserve and investigate uncertain cases.

The age gate may be replaced by the caller's review confirmation only in this
completed-task path; other protections remain. Branches are retained and any
nonzero final diff blocks removal. Tracked runtime/artifact/scratch detection
uses path heuristics; all ignored/untracked files block removal. There is no
verified archive command. Back up and hash-check data outside the worktree when
needed, but do not force or bypass the CLI if it still refuses removal.

Studio Herdr capacity is described in [Herdr capacity](request-entry.md#studio-herdr-worktree-capacity); the [Run-scoped procedure](request-entry.md#temporary-orchestration-capacity) applies when using Orca/AWO capacity. Testing and
independent review permit local `main` integration and safe cleanup within the
authorized task; remote push, deployment and production changes remain separate.

## Watch

```bash
./bin/awo watch myapp
./bin/awo watch myapp --json
./bin/awo watch myapp --notify
```

Watch performs one scan. Default thresholds are 24 hours for notice, 72 for
stale and 168 for action required; reaching `max_worktrees` also alerts.
Notifications are optional and macOS-specific. See the launchd helper for
periodic execution. AWO does not clean up worktrees automatically during watch.

For host free-space alerts with persistent transition tracking, use the separate
[`awo disk check` / `awo disk launchd` commands](disk-watch.md). They default to
10 GB warning, 5 GB critical, and 15 GB recovery, with configurable thresholds.

## Agent sessions

```bash
./bin/awo sessions --json
./bin/awo watch myapp --sessions --json
```

Session inspection is host-wide and read-only. It does not establish which
project/worktree a process uses; correlate sessions manually. Command arguments
are not collected. Age is not proof of inactivity, and no process is killed.

## Orca terminals

Terminals pile up when finished agents leave their shells behind or a
conversation is reopened in a new tab. Inspect one project's terminals:

```bash
./bin/awo terminals myapp
./bin/awo terminals myapp --close-safe          # preview what would close
./bin/awo terminals myapp --close-safe --apply  # close them
```

Each terminal in the project's checkouts is classified:

| State | Meaning | Closed by `--close-safe --apply` |
|---|---|---|
| `SELF` | the terminal running the command | never |
| `WORKING` | agent with recent output | never |
| `IDLE_AGENT` | live agent quiet past the threshold | never (reported only) |
| `EXITED` | agent exited; screen ends at a shell prompt after its resume hint | yes, when idle past the threshold |
| `DUPLICATE` | agent blocked because the conversation is open elsewhere | yes, when idle past the threshold |
| `IDLE_SHELL` | plain shell waiting at a prompt | yes, when idle past the threshold |
| `BUSY_SHELL` | plain shell not at a prompt (it may run a service) | never |
| `UNKNOWN` | Orca reported no activity time | never |

The threshold defaults to 12 hours (`--threshold-hours`). Before closing, each
candidate is re-read and skipped if its state changed. A truncated listing
refuses `--apply`. Closing a terminal does not delete the agent's conversation
history; it can be resumed later.

When two or more agents are working in the same checkout, the command prints a
warning: their uncommitted changes can end up mixed in one commit. Move one of
them to its own worktree; when using Orca, `awo start` can dispatch it.

## Work ledger and ownership

Uncommitted changes pile up when agents edit several repositories and nobody
remembers which session changed what. AWO keeps a work ledger:

```bash
./bin/awo hooks install            # preview the Claude Code hooks
./bin/awo hooks install --apply    # add them to ~/.claude/settings.json (backup first)
./bin/awo ledger who path/to/file  # which session touched this file
./bin/awo ledger files --terminal term_xxx
```

- `PostToolUse` runs `awo ledger record`: every Edit/Write/MultiEdit/NotebookEdit
  appends session, Orca terminal, repository and file to `~/.awo/ledger/*.jsonl`.
- Codex sessions are read from their rollout files (`awo ledger ingest-codex`,
  also run by `awo report`).
- `PreToolUse` runs `awo guard`: editing a file inside ANOTHER registered
  project's primary checkout shows a warning once per session and repository.
  `AWO_GUARD=block` denies instead; `AWO_GUARD=off` disables it.
- Both hooks are fail-open: an error never blocks the agent. Files changed by
  shell commands are not recorded and appear as unknown owner.

## Daily report

```bash
./bin/awo report                   # all registered projects
./bin/awo report --save --notify   # write ~/.awo/reports/YYYY-MM-DD.md
./bin/awo launchd install --job report --notify          # preview 09:00 job
./bin/awo launchd install --job report --notify --apply
```

For every checkout: uncommitted files grouped by owner session (and whether its
terminal is still open), unknown-owner files, tool-written runtime files
(ignore-list candidates), unpushed commits, branches more than 20 commits
behind base, and a warning when several agents work in one checkout.

## Retiring one terminal

```bash
./bin/awo terminals myapp --retire "part of title"          # preview
./bin/awo terminals myapp --retire term_1a2b --apply
```

The selector must match exactly one terminal. For a live agent that is idle at
its prompt, AWO sends one wrap-up request: save unsaved decisions, commit only
the files this session changed (explicit paths, never `git add -A`), no push.
The agent must answer with a line bound to a one-time token
(`AWO-RETIRE <token> DONE|BLOCKED`). AWO then re-checks git using the ledger
and closes the terminal only when nothing of that terminal is left
uncommitted. A busy agent, a BLOCKED answer, a missing answer or leftover files
keep the terminal open with the reason. Terminals without a live agent close
only when the ledger shows no uncommitted files of theirs.

## Shared modules

```bash
./bin/awo shared
./bin/awo shared --repo gitbap=~/gitbap --repo sns=~/repos/sns-marketer
```

Lists files with identical content in several projects, and files with the
same parent folder and name (e.g. `supabase/server.ts`) whose content has
diverged. Tool-managed folders (`.claude`, `.moai`, `node_modules`, ...) are
skipped. Use it to pick one home repository for a module before copies drift
further.

## macOS scheduling

Both helpers preview by default. Install a 09:00/18:00 job only when desired:

```bash
./bin/awo launchd install myapp --notify
./bin/awo launchd install myapp --notify --apply
./bin/awo launchd uninstall myapp --notify --apply
```

Use the same project and options when uninstalling. Optional `--config` selects
an absolute registry path, `--awo` selects the executable, and `--label` gives
multiple jobs distinct labels. Existing job files are not overwritten.
Application is macOS-only; live desktop integration needs platform validation.

## Limits

Semantic equivalence, verified artifact archival, GOOD BASE / STALE BASE labels
and reliable stacked-branch origin inference are deferred. A tiny final diff always needs review. Read the
[safety model](safety-model.md) and [roadmap](../ROADMAP.md) before applying
cleanup.

## Goal request entry when using Orca

Use `awo request TEXT [--goal GOAL]` to preview alias resolution and existing work.
Add `--apply` after inspection to reuse or create through `awo start`.
See [the entry guide](request-entry.md) for clarification actions, existing-goal
association, `--new-goal`, and the optional hub instruction snippet.
