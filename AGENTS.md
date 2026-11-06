# Agent Worktree Orchestrator — Workspace Contract

This repository is a control plane for operating AI coding work across multiple Git repositories.

The user's goal is product work. Git/worktree lifecycle management should be handled by the orchestrator within the safety rules below.

## Source of truth

- Project registry: `projects.yaml`
- Git/worktree operating skill: `skills/git-orchestrator/SKILL.md`
- CLI entry point: `bin/awo`
- Safety model: `docs/safety-model.md`

## Core rules

1. Never develop features directly on a configured base branch.
2. One independent goal should use one short-lived worktree.
3. Reuse an existing worktree when the user's request is a continuation of the same goal.
4. Independent Orca worktrees should use `--no-parent`.
5. `--no-parent` controls Orca lineage; it does not select the Git base.
6. `keeper new` starts from local `main`; if a project requires a different base,
   use its authorized creation flow and `keeper adopt` the resulting worktree.
7. Do not create speculative worktrees for future tasks.
8. Respect `max_worktrees`; use the applicable Herdr or Orca capacity procedure below.
9. Before creating a new worktree, inspect existing worktrees for overlap and cleanup candidates.
10. Do not auto-delete dirty, unique, unmerged, in-use, or uninspectable work.

## Coordinator and worker separation

On the Studio, the project lead is Claude in Herdr. Implementation is assigned to
a Codex worker in that project's Herdr space, bound to the exact task worktree;
final review is Antigravity. Use `gpt-6.1-terra` and select reasoning effort for
the task. Creating a worktree alone does not start a worker. Keep the primary
checkout as the lead's coordination context, and verify worktree creation, worker
readiness and turn start separately. Preserve active or ambiguous sessions and do
not move the coordinator into a worker checkout as a dispatch fallback.

For an authorized independent worktree, run:

```bash
python3 <AWO-primary>/keeper/keeper.py new <primary-repo> <task> --owner <lead-terminal> --until <YYYY-MM-DD>
```

For an existing worktree, check ownership and metadata, then run:

```bash
python3 <AWO-primary>/keeper/keeper.py adopt <path> --owner <lead-terminal> --task <task> --until <YYYY-MM-DD>
```

Respect capacity and record Run/lease information
when AWO applies. Start the worker through Herdr with its exact `--cwd`, using
`hc run` and `codex --no-daemon`, and place it in the project's Herdr space/tab.
The lead monitors the worker and retains the existing approval boundaries. Do not
automatically send input to another pane: it can submit an unsent draft.

### When using Orca

The existing `awo start` / Orca dispatch is still available when Orca is actually
selected; it is not a Herdr dispatcher. Use its exact-worktree, independent agent
terminal workflow, verify its receipt and preserve unknown or active terminals.
Its `--new-session` requires an exact `--worktree` and prior knowledge that no
worker is there; never bypass a known agent or incomplete listing. See
[Orca dispatch](docs/orca-integration.md).

## Natural-language entry

When using Orca, use `awo request` and the workflow in `docs/request-entry.md` for hub requests.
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
4. inspect the configured base and fetch only when authorized
5. inspect merge/rebase/cherry-pick state
6. inspect active worktrees
7. reuse same-goal worktree if present
8. detect overlap on shared files
9. create a new worktree only when needed

## Capacity and completed worktrees

On Studio, use `keeper new` / `adopt` for the Herdr workflow, recording the
owner, task and expected end. Inspect reuse, capacity and file overlap first;
never open speculative worktrees or bypass a limit. See the
[Herdr capacity guidance](docs/request-entry.md#studio-herdr-worktree-capacity).
When using Orca/AWO capacity, use its [Run-scoped lease and recovery procedure](docs/request-entry.md#temporary-orchestration-capacity).
Never overwrite another Run; preserve active or uncertain worktrees.

For each finished unit, after project tests and Antigravity final review pass,
the lead has the work merged into **local** `main` (fast-forward when possible,
otherwise a merge commit), runs project tests on `main`, records the merge, and
closes the worktree using the safety checklist. Do not wait until the end of a
long task. Jake's approval is not needed for this authorized local integration;
`merge_policy: manual` does not turn local `main` integration into a Jake gate.
Do not force a refused cleanup: preserve data and record the reason.

Remote push, deployment, publishing, applying to the Mac mini, production DB
changes, external sending and stricter project/risk rules remain separate
approval boundaries.

## Independent task when using Orca

For the optional Orca workflow, use the equivalent of:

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
2. inspect the configured base and fetch only when authorized
3. compute ahead/behind
4. update from base when necessary
5. run configured validation
6. inspect diff
7. classify risk
8. for Studio finished units, integrate local `main` and test it as above; honor
   `merge_policy` for PR/remote decisions without inventing a local approval gate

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

Application requires `--worktree` or `--all-safe`, `--reviewed-cleanup` and
`--processes-checked`, plus a unique completed task and current executed
validation. Verify local `main` contains HEAD, zero unique patches and zero
final tree difference; check sessions and processes and preserve all ignored,
untracked, dirty, artifact-bearing, locked or uncertain work. Review confirmation
is the caller's assertion, not automatic proof. A reviewed completion may replace
the age gate only after the other checks pass. Unpushed commits contained in local
`main` need no push for this check. Keep branches and never force refusal; see
the safety model for limits and recovery.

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
