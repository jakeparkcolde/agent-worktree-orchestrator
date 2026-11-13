<p align="center">
  <img src="docs/assets/awo-mark.svg" width="88" height="88" alt="AWO branching worktree logo">
</p>

# Agent Worktree Orchestrator

**One goal. One worktree. A clearer path from task to cleanup.**

A small CLI and operating contract for managing AI coding work across Git repositories with Orca, Codex, and Claude. Inspect worktrees, start independent tasks from a configured base, and preview cleanup before removing merged work.

[![CI](https://github.com/jakeparkcolde/agent-worktree-orchestrator/actions/workflows/ci.yml/badge.svg)](https://github.com/jakeparkcolde/agent-worktree-orchestrator/actions/workflows/ci.yml)
[![Version](https://img.shields.io/badge/version-0.2.0-blue)](https://github.com/jakeparkcolde/agent-worktree-orchestrator/blob/main/CHANGELOG.md)
[![Status](https://img.shields.io/badge/status-experimental-orange)](#status)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

**English** · [한국어](README.ko.md)

[Quick Start](#quick-start) · [Why](#why) · [Safety](#safety) · [Usage guide](docs/usage.md)

## Why

Parallel coding creates more than code: branches drift, worktrees accumulate, and agents can collide on shared files. AWO gives the human or supervising agent a repeatable workflow and a shared project registry.

- **Keep work tied to a goal.** The operating contract calls for reusing a worktree when continuing the same task.
- **Start independent work deliberately.** The CLI sets the configured base ref, uses Orca `--no-parent`, and checks the worktree limit.
- **Make Git state visible.** Status and finish commands report the state you need to review before merging.
- **Preserve unfinished work.** Cleanup defaults to a preview and checks Git state before removal.

## Use cases

| Situation | How AWO helps |
| --- | --- |
| You work across several repositories | Store paths, base refs, and workflow preferences in `projects.yaml`. |
| You start an independent fix or feature | Create an Orca worktree and launch a Codex or Claude task. |
| You return to an existing goal | Inspect status, then reuse the worktree under the operating contract. |
| You have finished and merged a task | Preview cleanup; apply it only to eligible worktrees. |

## Quick Start

Requires **macOS or Linux, Git, Bash, and Python 3**. Task creation also requires the **Orca CLI** and the **Codex or Claude CLI** you intend to launch. The target repository must already exist locally with an accessible `origin` remote and base ref.

### 1. Clone and configure

```bash
git clone https://github.com/jakeparkcolde/agent-worktree-orchestrator.git
cd agent-worktree-orchestrator
cp projects.example.yaml projects.yaml
```

Edit `projects.yaml` with your editor. Keep the example's simple indentation and replace the project entry with your repository details:

```yaml
projects:
  myapp:
    path: "/absolute/path/to/myapp"
    base_ref: "origin/main"
    max_worktrees: 3
    default_agent: "codex"
    merge_policy: "manual"
    test_command: "npm test"
    lint_command: "npm run lint"
    typecheck_command: "npm run typecheck"
```

Use validation commands appropriate to your project. They are guidance for the supervising agent; `finish` does not run them. `max_worktrees` includes the primary checkout, so `3` allows up to two additional worktrees.

### 2. Check the environment and current work

```bash
./bin/awo doctor
./bin/awo status myapp
./bin/awo audit myapp
./bin/awo watch myapp
```

`doctor` checks tool availability and the configuration file's presence. Review existing work before starting: reuse an existing worktree for the same goal and coordinate overlapping file edits.

### 3. Start an independent task

On Studio, the Claude lead uses a separate Codex worker in the project's Herdr
space, with final review by Antigravity. Create or adopt the exact task worktree
with [`keeper`](keeper/README.md), recording the lead, task and expected end;
start the worker with Herdr `hc run --cwd <worktree>` and `codex --no-daemon`.
Check worker readiness and task start separately. `awo start` below is the
existing Orca integration; it does not start a Herdr worker. Avoid automatically
sending input to another pane, where it can submit a person's draft.

#### When using Orca

```bash
./bin/awo start myapp fix-login codex \
  "Fix the intermittent login failure and add regression tests."
```

This checks the configured base and worktree count, then requests an independent Orca worker with the explicit goal. `--no-parent` controls Orca lineage; the configured base selects the Git starting point. Inspect the dispatch receipt before claiming the worker is ready or running.

The primary checkout remains the coordinator's dispatch context, available for
other task assignments. In this Orca workflow, use a separate Orca worker
terminal bound to the exact task worktree, with the goal explicitly delivered.
Treat **worktree created**, **session ready**, and **turn started** as separate
facts. If dispatch stops partway, preserve the worktree and repair the handoff;
the coordinator must not enter it and implement as an automatic fallback.
See [Orca dispatch](docs/orca-integration.md) for evidence and reuse details.
An existing worktree with no terminals receives a separate Codex/Claude worker.
Unknown existing terminals block dispatch by default. If you know they are only
shells with no worker, explicitly add `--new-session` alongside `--worktree PATH`;
a positively identified agent still blocks duplication.

### 4. Validate and review

Run your project's tests, lint, and type checks in the task worktree, review the diff, and commit the intended changes. Then run:

```bash
./bin/awo finish /absolute/path/to/task-worktree
```

`finish` reports ahead/behind counts, changed files, filename-based risk candidates, and upstream status. It compares against `origin/HEAD`, falling back to `origin/main`; it currently does not read the project's `base_ref`. Review against your configured base separately if it differs. Follow your merge policy to open a PR or merge.

For a registered task, `awo task finish PROJECT TASK_ID` previews the remaining
lifecycle steps. Explicit `--apply --validate COMMAND` records executed checks;
committing selected files, closing a session and cleanup each require their own
options. `task diagnose` verifies the binding even when only its device number
has changed; other identity changes require manual review. See [the lifecycle guide](docs/work-lifecycle.md).

### 5. Preview cleanup after merging

```bash
./bin/awo cleanup myapp
```

After testing, independent review, local `main` integration and checking
processes, the caller can request cleanup of the exact completed task with:

```bash
./bin/awo cleanup myapp --worktree /absolute/path/to/task-worktree --apply --reviewed-cleanup --processes-checked
```

`REVIEW_REQUIRED` is not a safety verdict. The caller's review and process
confirmations do not prove future inactivity; AWO preserves ignored/untracked
data and refuses uncertain cases. See [the safety model](docs/safety-model.md).

## Architecture

```mermaid
flowchart TD
    H[Human goal] --> O[Human or supervising agent]
    C[AGENTS.md + projects.yaml + operating skill] --> O
    O --> A[AWO CLI: status and start]
    A --> R[Orca: configured base + no-parent]
    R --> W[Task worktree: Codex or Claude]
    W --> V[Run project checks + awo finish]
    V --> M[Human or external workflow: review and merge]
    M --> P[awo cleanup: preview]
    P --> G{Reviewed task, Git, session and process checks pass?}
    G -->|Yes| D[Remove eligible worktree without force]
    G -->|No| K[Keep worktree]
```

AWO supplies scripts and policy. The human or supervising agent coordinates goals, validation, approval, and merging; Orca runs the worktree task. See [architecture](docs/architecture.md) and [Orca integration](docs/orca-integration.md).

## Safety

> If safety cannot be proven, preserve the work.

Cleanup is **dry-run by default**. Applying requires `--worktree <exact-path>`
or `--all-safe`, plus `--reviewed-cleanup` and `--processes-checked`. A unique
completed task with current executed validation is required. A reviewed completion
may replace the age gate but not other protections. AWO compares topology, patch equivalence and
final tree differences separately; a nonzero final diff prevents removal.
Dirty state, artifacts, tracked runtime and incomplete evidence block cleanup.
Removal uses Git without force and preserves branches.

Unknown creation time is treated conservatively: protection starts when AWO
first discovers the worktree. Audit defaults are 24 hours ACTIVE and 72 hours
ACTIVE_IDLE for a clean checkout. Inspection does not certify semantic
identity or verified archival. See the [v0.2 roadmap](ROADMAP.md) for limits.

The operating contract prohibits automatically using `orca worktree rm --force`, `git branch -D`, `git reset --hard`, `git clean -fd`, or `git push --force`.

Human approval is required for schema/migrations, authentication/authorization, billing/payments, production infrastructure, secrets, destructive data operations, permissions, breaking external APIs, and major architecture changes. Filename-based risk hints are not a complete risk assessment.

| Merge policy | Responsibility |
| --- | --- |
| `manual` | A human decides PR/remote merge actions. Studio local `main` integration follows the policy below. |
| `review` | The supervising workflow follows PR review. |
| `auto` | An external orchestrator may merge low-risk work after validation. |

On Studio, a finished unit that passes tests and Antigravity review is integrated into local `main`, tested on `main`, then safely closed without waiting for Jake. `manual` does not add a local integration gate. Remote push, deployment, publishing, applying to the Mac mini, production DB changes and external sending remain separate approval decisions. These policies guide the supervising workflow; the CLI does not enforce approval or merge PRs. Read the [safety model](docs/safety-model.md) and [workspace contract](AGENTS.md).

## Status

**v0.2.0 · Experimental.** Start with `merge_policy: "manual"` on repositories recoverable from remote backups.

The v0.2 audit adds content evidence and discovery metadata to worktree
inspection. Watch alerts use 24/72/168-hour thresholds and the project worktree
limit. Optional macOS notifications and launchd scripts support periodic checks.
Verified archival and automatic semantic-equivalence certification are deferred.
`awo request` reuses worktrees associated with the same normalized goal. Semantic
goal matching, overlap coordination, configured test execution, PR creation and
merging remain duties of the human or supervising agent.

See the [v0.2 roadmap](ROADMAP.md) and [changelog](CHANGELOG.md).

## Goal-based entry when using Orca

Register pipe-separated `aliases` in `projects.yaml`, then let the supervising
agent pass a concrete `--goal` to `awo request`. Missing goals or ambiguous
projects return a clarification action without creating a worktree.

```bash
./bin/awo request 'AWO my app' --goal 'Fix missing notifications'
./bin/awo request 'AWO my app' --goal 'Fix missing notifications' --apply
```

Preview existing work first. Application reuses an associated goal or calls
`awo start` with the configured base and Orca `--no-parent`. Unregistered worktrees
require inspection before selecting `--worktree PATH` or declaring `--new-goal`.
The default `--agent none` selects or creates a worktree only; it does not start a worker or authorize the coordinator to implement there.
See the [entry and hub integration guide](docs/request-entry.md).

For ambiguous requests, opt in with `--advise jev` to receive project/existing-goal
and request-type recommendations. Advice preserves rule decisions and is disabled
with `--apply`. See [data scope, credentials, evaluation and rollback](docs/jev-advice.md).

## Documentation and contributing

- [Usage guide](docs/usage.md) — command details
- [Operating skill](skills/git-orchestrator/SKILL.md) — guidance for supervising agents
- [Contributing](CONTRIBUTING.md) — small, auditable changes welcome
- [Security policy](SECURITY.md) — reporting security issues

Safety changes should include a regression test when possible.

## License

[MIT](LICENSE)

## CLI 작업 관리

`awo board`, `awo task`, `awo resource`로 작업판·인계·실행 자원을 관리합니다.
[사용법과 안전 경계](docs/work-lifecycle.md) · [AWO 전용 거점 템플릿](examples/awo-hub/AGENTS.md)

## Studio-wide worktree keeper

The independent [keeper](keeper/README.md) inventories Studio worktrees and primary checkouts across all repositories, including those outside AWO, and prepares dashboard notes and optional Git snapshots. It defaults to reporting; scheduled operation, cleanup and hooks remain subject to the documented gates.
