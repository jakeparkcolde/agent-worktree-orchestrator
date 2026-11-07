# Safety model

If safety cannot be proven, preserve the work.

## Separate evidence from permission

Topology-unique commits describe ancestry. `git cherry` describes patch
identity and does not fully account for merge resolution. A final tree diff
compares the selected base with the worktree HEAD; it can include changes
added only on the base. None of these measures alone authorizes removal.
A small nonzero diff is not proof of semantic equivalence.

Cleanup is a preview by default. Applying cleanup requires a selected
`--worktree` or explicit `--all-safe`, plus `--reviewed-cleanup` and
`--processes-checked`; each selected worktree still needs its own verified
completed task and safety checks. Branch history is retained. A cleanup
preview uses `REVIEW_REQUIRED` for Git-clean candidates; this is not proof of
review, session absence, process absence, or removal eligibility.

## Parallel capacity and completion

Jake authorizes Studio capacity for actual independent parallel tasks and local
`main` integration followed by safe cleanup after testing and independent review.
Follow the [capacity procedure](request-entry.md#temporary-orchestration-capacity);
the Run-scoped overlay does
not edit the registry. Record the owner, limit and recovery checkpoint, use
official AWO flows, and release or reconcile the overlay at close-out. Never
overwrite another Run or remove a protected worktree to meet the original limit.
This authorization does not include push, deployment, publishing, production
changes or exceptions to stricter project/risk rules.

## Cleanup gates

- Preserve the primary checkout and active, dirty, conflicted, locked, unique
  or uninspectable worktrees; an absent or incomplete session/process check blocks.
- Require local `refs/heads/main` to contain HEAD, zero unique patches and zero
  final tree differences. Commits already contained in local `main` need no push.
- Require a unique completed task, current executed validation and caller-asserted
  independent review. `--reviewed-cleanup` records the assertion; it does not
  independently verify review or Run ownership. The caller checks other processes.
- Preserve dirty, untracked and ignored artifacts and runtime files. For a
  reviewed completed worktree only, tracked files already preserved in an
  identical local-main tree do not by themselves block cleanup.
- Preserve any worktree whose safety cannot be determined.
- Use non-force Git worktree removal; never delete a branch as a side effect.

Even a merged branch may be refused because the base has moved and its final
tree now differs. This conservative behavior is intentional.

## Time and metadata

A commit date is not a worktree creation date. A newly discovered checkout is
protected from its first observation. Persisted observation metadata provides
continuity, but is not a tamper-proof audit trail. Losing metadata restarts
protection. Default creation/idle protection is 24/72 hours; activity is
tracked separately from merely being seen. State is stored under the Git
common directory at `awo/worktrees.json`; it is not placed in the tracked
working tree. `created_at` remains unknown for discovered worktrees; Unix
`first_seen_at`, `last_seen_at`, and `last_activity_at` track observation.
An Orca source label is inferred from the path, not confirmed by Orca metadata.
For a completed task, the explicit review assertion may replace the time gate;
it does not bypass any other cleanup gate. Audit/watch keep their normal age rules.

## Files and sessions

File classification uses path/extension heuristics; it cannot recognize every
artifact by meaning. All ignored/untracked files block cleanup regardless of
category. Runtime, artifacts, scratch and code are different categories, not exemptions
from preservation. Tracked runtime, scratch and artifacts unique to a worktree
are not automatically removed. Files identical in the contained local-main tree
remain preserved by that tree. Archive verification is deferred;
manually archiving a directory does not grant cleanup permission.

For completed cleanup AWO checks Orca's session listing and `lsof` twice; for
Keeper-registered Herdr work it also checks every local Herdr launch and
foreground directory, failing closed on incomplete or changing listings. The
caller also confirms process checks. Missing or incomplete evidence blocks
removal. These observations do not prove that a process without an open path
cannot later access it, or prevent a new file or process after the last check;
preserve and defer if usage remains uncertain. Process age does not prove
inactivity, and AWO never kills a process. Do not publish process arguments.

## Prohibited automatic operations

No force worktree removal, forced branch deletion, hard reset, recursive clean,
force push or artifact deletion. Session termination requires explicit lifecycle
close options and the documented preservation, idle and screen checks.
`task finish --apply` can execute caller-supplied `--validate` commands and,
only with the corresponding explicit options, commit selected changes, close a
verified session or perform the guarded task-bound cleanup. It does not merge or
push. Project-configured validation is not executed implicitly; independent review
remains the supervising workflow's responsibility. See [work lifecycle](work-lifecycle.md).
