---
name: git-orchestrator
description: Manage project selection, Git worktrees, Herdr or Orca worker handoffs, merge readiness, risk gates, and safe cleanup.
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
CLI path and `AWO_PROJECTS_FILE`. On Studio, follow the Herdr workflow in
`AGENTS.md`; `awo request` and `awo start` use the existing Orca integration and
do not dispatch Herdr workers.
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
When using Orca, use `task resume PROJECT ID --agent codex|claude` for a registered
worker. Unknown or multiple workers block creation in either environment.
A hub stays on its main branch. Do not modify hub instructions automatically;
prepare the exact integration snippet for the user when needed.

When using Orca, explicit user intent needs no AWO prefix. In an existing task, “another topic later”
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
3. inspect the base and fetch remote refs only when authorized
4. verify base ref exists
5. detect Git operation in progress
6. inspect dirty state
7. inspect worktree count
8. inspect same-goal worktree
9. inspect likely file overlap
10. preview cleanup if at limit; apply only with explicit authorized selection

## Studio capacity and completed work

Jake authorizes temporary capacity for actual independent parallel Studio tasks
and local `main` integration followed by safe cleanup after testing and independent
review. No repeat approval is needed for these actions within the authorized task;
push, deployment, operations and stricter project/risk rules remain separate.
Follow [the capacity procedure](../../docs/request-entry.md#temporary-orchestration-capacity).
Inspect reuse and overlap,
record owner, goal, limits and checkpoint in the Run, and use the smallest needed
Run-scoped capacity overlay and official AWO creation flow. Do not edit the
registry to bypass capacity or overwrite another Run. Release or reconcile at
the checkpoint, including failure or cancellation, preserving excess worktrees.

Review and integrate verified work into local `main`, then preview and use official
cleanup only after its independent review, identity, validation, session, process
and data-preservation checks. A caller assertion is not automatic review proof.
Preserve unmerged, unique, dirty, artifact-bearing, in-use or uncertain work and
record deferred paths and reasons; never force a refusal. Completion does not
grant remote push or deployment authority.

## Coordinator and independent worker handoff

On Studio, the Claude lead keeps the primary checkout for coordination. The
Codex worker uses the exact task worktree in the project's Herdr space; create or
adopt it with `keeper/keeper.py new` or `adopt`, recording lead terminal, task,
and expected end. Use `hc run` with the exact `--cwd`, `codex --no-daemon`, and
`gpt-6.1-terra`; choose effort to fit the task. Final review is Antigravity.
Confirm creation, readiness and turn start separately; preserve active or unknown
sessions. Do not automatically send input to another pane, where it may submit a
draft. The lead monitors and closes its own completed workers under the local rules.

### When using Orca

`awo start` still dispatches an independent Orca agent terminal; it does not
launch a Herdr worker. For a new Orca goal use its explicit task and goal; for an
existing same-goal worktree select the exact path. Unknown terminal identity
blocks reuse by default. `--new-session` requires `--worktree` and established
knowledge that no worker is present; it never overrides a known agent or an
incomplete listing. Verify the returned binding before reporting handoff success;
`--no-parent` controls Orca lineage, not the Git base. On failure preserve the
worktree and repair the handoff without creating duplicate workers. See
[Orca integration](../../docs/orca-integration.md).

## During work

- keep the goal narrow
- commit meaningful checkpoints
- avoid unrelated refactors
- add/update tests
- periodically inspect base movement on long tasks
- update the appropriate Herdr or Orca worktree status when useful

## Merge readiness

Compare against the configured base; fetch only when separately authorized:

```bash
git rev-list --left-right --count <base>...HEAD
```

If base moved significantly, synchronize and re-run validation.

Prefer a non-destructive update appropriate to the project; preserve commit
ancestry when local-main containment is required. Push is a separate authorization
and is not part of this workflow. Never force-push.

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

Follow `docs/safety-model.md`: preserve primary, active, dirty and unknown
worktrees. Require local `main` HEAD containment, zero unique patches and zero
final tree diff; preserve artifacts, runtime, ignored/untracked and hidden tracked
state. Preview by default. Application needs `--worktree PATH` or `--all-safe`,
`--reviewed-cleanup`, `--processes-checked`, current executed validation and a
completed task. The caller must independently confirm review and process checks;
the CLI does not prove future inactivity. A reviewed completed task may replace
the age gate, but no other protection. Keep branches and do not force deletion.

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
