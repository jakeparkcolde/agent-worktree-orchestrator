# Agent Worktree Orchestrator — Workspace Contract

This repository is a control plane for operating AI coding work across multiple Git repositories.

The user's goal is product work. Git/worktree lifecycle management should be handled by the orchestrator within the safety rules below.

## Source of truth

- Project registry: `projects.yaml`
- Git/Orca operating skill: `skills/git-orchestrator/SKILL.md`
- CLI entry point: `bin/awo`
- Safety model: `docs/safety-model.md`

## Core rules

1. Never develop features directly on a configured base branch.
2. One independent goal should use one short-lived worktree.
3. Reuse an existing worktree when the user's request is a continuation of the same goal.
4. Independent Orca worktrees should use `--no-parent`.
5. `--no-parent` controls Orca lineage; it does not select the Git base.
6. Set/use the configured repo `base_ref` for independent work.
7. Do not create speculative worktrees for future tasks.
8. Respect `max_worktrees`; temporary capacity requires the scoped authorization and Run record below.
9. Before creating a new worktree, inspect existing worktrees for overlap and cleanup candidates.
10. Do not auto-delete dirty, unpushed, unique, or unmerged work.

## Coordinator and worker separation

The primary checkout (for example `agents/main`) is the dispatcher's coordination
context. Keep it available for assigning independent work and collecting results.
Implementation belongs to a separate Orca agent terminal bound to the exact
selected worktree. Creating a Git worktree alone does not complete a handoff.

- Resolve a concrete project and goal; reuse an existing worktree for the same goal.
- Deliver the goal explicitly to the separate worker; verify the selected path.
- Unknown terminal metadata does not prove an idle shell. Use `--new-session`
  with exact-path reuse only when the user has established that no worker is
  there; never bypass a positively identified agent or incomplete listing.
- Report worktree creation, session readiness and turn start as separate states.
- Claim a running task only when worker execution evidence supports it.
- If dispatch fails, preserve the worktree and report the incomplete stage.
- Never change the coordinator's directory into the worktree and implement the
  task there as an automatic fallback. Repair or retry the independent dispatch.
- Coordinate overlapping files before parallel dispatch; no speculative workers.

This is an operating contract. It does not imply background monitoring by the CLI.

## Natural-language entry

Use `awo request` and the workflow in `docs/request-entry.md` for hub requests.
The supervisor supplies a concrete goal, inspects existing work and uses the returned
path. Default `--agent none` selects/creates a worktree only, without dispatching a
worker. Keep the coordinator in its checkout and explicitly dispatch an authorized
independent worker. Never implement in the coordinator as a fallback.
Do not install hub instructions or infer a goal from a project mention alone.
Explicit intent does not require an AWO prefix: “later” means task add only,
“open separately” means related task add then task start, and “return” means
resume the exact existing task ID. A related task is independent, not Git stacking.

## Start workflow

Before work:

1. identify target project
2. load `projects.yaml`
3. run `bin/awo status <project>`
4. fetch remote refs
5. inspect merge/rebase/cherry-pick state
6. inspect active worktrees
7. reuse same-goal worktree if present
8. detect overlap on shared files
9. create a new worktree only when needed

## Temporary orchestration capacity

Only when the user has authorized extra worktrees for a specific orchestration
goal may the coordinator temporarily adjust that project's `max_worktrees`.
Before changing it, record the goal, authorization, original and temporary limits,
reason, restoration checkpoint and responsible Run/coordinator in that Run.
Inspect reuse and safe cleanup first; read-only review needs no extra worktree.
Use the smallest necessary increase, then create through official AWO flows
(`request`/`start`/`task start`), never direct Git/Orca creation to bypass the cap.
Do not permanently raise limits or automatically change global settings.

At the recorded checkpoint (including cancellation or failed dispatch), the
responsible coordinator restores and verifies the original limit, previews
cleanup, and applies official cleanup only to explicitly selected, authorized,
safe targets. Preserve and record deferred worktrees, including those still in
use; restoring the limit does not require deleting them. Completion grants
neither deletion nor merge permission. Record restoration, cleanup results and
remaining count in the Run; see [the full procedure](docs/request-entry.md#temporary-orchestration-capacity).

## Independent task

Use the equivalent of:

```bash
orca worktree create \
  --repo id:<repo-id> \
  --name <task-name> \
  --no-parent \
  --agent <codex|claude> \
  --prompt "<goal>" \
  --json
```

The repo base ref must already be configured separately.

## High-conflict files

Treat these as coordination hotspots:

- package manager lockfiles
- package manifests
- database schemas
- migrations
- shared layout/design-system files
- shared API types/contracts
- auth configuration
- deployment configuration

Avoid assigning overlapping edits to parallel agents.

## Before merge

1. ensure intended changes are committed
2. fetch the configured base
3. compute ahead/behind
4. update from base when necessary
5. run configured validation
6. inspect diff
7. classify risk
8. follow `merge_policy`

## Risk

Human approval is mandatory for:

- database schema/migrations
- authentication/authorization
- billing/payments
- production infrastructure
- secrets/credentials
- destructive data operations
- permission model changes
- breaking external APIs
- major architecture changes

## Cleanup

Default cleanup is dry-run.

Do not automatically run:

```bash
orca worktree rm --force
git branch -D
git reset --hard
git clean -fd
git push --force
```

Application requires an explicit `--worktree` or `--all-safe` selection.
Only remove a non-primary worktree when it is clean, its HEAD is fully contained
in the configured base, it has no unpushed unique commits, and both patch-unique
count and final tree diff are zero. Preserve newly discovered/recently active
worktrees, artifacts, tracked runtime/scratch, ignored/untracked files and
uninspectable state. Never infer safety from an old commit timestamp or a small
diff. Keep branches after removing eligible worktrees. See the safety model for
metadata and protection defaults.

## Reporting

Prefer a short result:

```text
✓ project / goal complete
✓ validation passed
✓ PR/merge status
✓ cleanup status
active worktrees: N
```

Only surface Git details when they require user action.
