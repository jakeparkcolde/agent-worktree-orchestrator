---
name: git-orchestrator
description: Manage project selection, Git worktrees, Orca agent handoffs, merge readiness, risk gates, and safe cleanup.
---

# Git Orchestrator

## Objective

Minimize human Git administration while preventing work loss and long-lived branch drift.

Priority:

1. preserve user work
2. minimize base drift
3. keep worktrees short-lived
4. avoid parallel edit overlap
5. automate only when safety is observable

## Natural-language entry from a hub

For “AWO … work” requests, read `docs/request-entry.md` and use a fixed absolute
CLI path and `AWO_PROJECTS_FILE`. Resolve registered aliases with `awo request`.
Extract a concrete goal from the user's request; ask if absent. Never substitute
a broad project name for a goal. AWO is the command prefix, not a project match.

Preview worktrees, known goals and changed files before applying. For a continuation,
use the recorded goal wording; for unregistered work inspect the branch, requirements
and changes before `--worktree PATH --apply`. Use `--new-goal` only after checking
that unregistered worktrees have different goals. Do not infer identity from a
branch name alone. Respect clarification and blocked actions without retrying
creation blindly. Check for overlapping edits before a new independent task.

Default `--agent none` selects/creates a worktree only. It does not dispatch a worker
or authorize implementation by the coordinator. Before starting a new implementation
task (when the user has not already specified solo vs orchestration), ask the user to
choose between **① 빠른 단독 구현 (단일 에이전트)** and **② 심층 오케스트레이션 구현
(총괄 + 구현 + 독립 검토)**, placing `(Recommended)` on whichever matches the task's
complexity and risk (`/Users/koldeumaegmini/.claude/rules/implementation-mode-gate.md`).
Explicitly dispatch an authorized
independent worker and verify its exact path under the repository instructions.
For registered work use `task resume PROJECT ID --agent codex|claude` to verify and
switch to one existing worker, or create one only when no terminal exists.
Unknown or multiple workers block creation.
A hub stays on its main branch. Do not modify hub instructions automatically;
prepare the exact integration snippet for the user when needed.

Explicit user intent needs no AWO prefix. In an existing task, “another topic later”
means `task add PROJECT GOAL --related-to CURRENT_ID` only; “open a separate task”
means add then `task start PROJECT NEW_ID --agent codex|claude`; “return to the old
topic” means resume its exact ID. A new idea alone never creates a window.
Related goals remain independent IDs, states, files and sessions. Jev similarity
must never override explicit separate-topic intent. Relationships do not imply Git
stacking or permission to copy unfinished changes or the full conversation.
Prepare these rules only in AWO docs/templates; do not modify external AGENTS files
or claim existing sessions have automatically reloaded them.

## New worktree decision

Do not create a new worktree for:

- research-only tasks
- code review with no edits
- a continuation of the same existing goal
- an already-active identical task

Create an independent top-level worktree for:

- a new feature
- an independent bug fix
- an independent refactor
- a change intended for its own PR

Only create stacked/child work when the new task genuinely requires an unmerged parent change.

## Preflight

1. resolve project config
2. verify repo path
3. fetch remote refs
4. verify base ref exists
5. detect Git operation in progress
6. inspect dirty state
7. inspect worktree count
8. inspect same-goal worktree
9. inspect likely file overlap
10. preview cleanup if at limit; apply only with explicit authorized selection

## Temporary capacity for approved orchestration

Follow [the capacity procedure](../../docs/request-entry.md#temporary-orchestration-capacity).
Choosing orchestration alone does not authorize raising `max_worktrees`: the user
must authorize temporary extra worktrees for this goal. Inspect reuse and cleanup
first; read-only independent review requires no extra worktree. Before any change,
record the goal and authorization, config path/project key, original and temporary
limits, reason/minimal extra count, restoration checkpoint and responsible
Run/coordinator in that Run. Coordinate with any Run already using temporary capacity.

Temporarily change only the authorized project's limit by the minimum necessary,
verify it, then use official AWO request/start/task start. Never bypass the limit
with direct Git/Orca creation, permanently raise it or automatically change global
settings. The responsible coordinator restores and verifies the original limit at
the recorded checkpoint, including cancellation/dispatch failure; interruptions
require a durable pending-restoration handoff. Do not overwrite another Run's change.

At close-out preview official cleanup and apply only to explicitly selected,
authorized safe targets. Completion is neither deletion nor merge permission.
Preserve unmerged/unique/dirty/artifact-bearing/in-use or otherwise protected
worktrees and record deferred paths/reasons, restoration result and remaining
count in the Run. Restoration does not depend on deletion: preserve excess
worktrees and block new creation while over the restored limit.

## Coordinator and independent worker handoff

Keep the primary checkout as the coordinator's dispatch context. Its role is
project selection, goal assignment, overlap coordination and result collection.
Actual implementation runs in a separate Orca agent terminal bound to the exact
selected worktree. Never `cd` the coordinator into that worktree and implement
as a fallback when independent dispatch is incomplete.

For a new goal use AWO's start flow with an explicit task name, agent and goal.
For the same goal select the registered existing worktree by exact path.
Unknown terminal identity blocks reuse dispatch by default. `--new-session`
requires `--worktree` and explicit knowledge that existing terminals contain no
worker; it never overrides a known agent or incomplete listing. Do not infer
idle-shell status from missing agent metadata. Verify
the binding before reporting the handoff confirmed; do not use an implicit active terminal.
`--no-parent` controls Orca lineage, while the configured base selects the Git
starting point for new worktrees. Reuse must preserve existing worktree state.

Report these facts separately:

1. Worktree created or selected: the exact Git path is known.
2. Session ready: a separate worker terminal exists and is bound to that path.
3. Turn started: execution evidence confirms the worker received the goal and
   began the task. Sending text alone must not be reported as completed work.

On failure, report the last verified stage and preserve the worktree. Repair or
retry dispatch without starting a duplicate worker. Do not claim automatic
background monitoring or natural-language routing unless separately implemented.

## During work

- keep the goal narrow
- commit meaningful checkpoints
- avoid unrelated refactors
- add/update tests
- periodically inspect base movement on long tasks
- update Orca worktree comment/status when useful

## Merge readiness

Fetch base and compare:

```bash
git fetch --prune origin
git rev-list --left-right --count <base>...HEAD
```

If base moved significantly, synchronize and re-run validation.

Prefer rebase for a private feature branch when history rewrite is safe.
If force-pushing after rebase, use `--force-with-lease`, never `--force`.

## Validation

Run project-configured commands when present:

1. targeted tests
2. test suite
3. lint
4. typecheck
5. build if relevant

Never report success for a command that was not run or did not pass.

## Risk gates

LOW:
- docs
- copy
- small UI
- tests
- obvious bug fix
- behavior-preserving refactor

MEDIUM:
- general features
- shared components
- dependencies
- APIs
- multi-module edits

HIGH:
- DB schema/migrations
- auth
- billing/payments
- permissions
- production infra
- secrets
- destructive data changes
- breaking external API
- major architecture change

HIGH requires human approval.

## Cleanup

Follow `docs/safety-model.md`: primary/recent/dirty/unknown worktrees remain
protected. Require HEAD containment, zero unique patches and zero final tree
diff; preserve artifacts, runtime, ignored/untracked and hidden tracked state.
Preview by default. Application needs `--worktree PATH` or explicit `--all-safe`.
Keep branches. Reaching the worktree limit does not authorize deletion.

Never auto-use:

```bash
orca worktree rm --force
git branch -D
git reset --hard
git clean -fd
git push --force
```

If state is ambiguous, preserve the worktree and report why.

## Explicit lifecycle intent

“This needs more fixing” continues the same task ID. “Set this aside” means save
next action and validation, then use explicit `task park --close` from the
coordinator only when the user requested closing and preservation/process checks
are complete. Default park never closes. Close requires one exact connected agent,
official tui-idle and screen verification, durable handoff, then revalidation.
Busy, unknown, multiple, draft-bearing or self terminals remain open. Do not send
retirement prompts, auto-commit, kill processes or delete worktrees for this flow.
