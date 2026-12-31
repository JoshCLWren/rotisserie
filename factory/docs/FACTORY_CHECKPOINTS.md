# Deterministic persisted factory work

Owner correction (2026-11-15, #5183): preserved code is the actual resumable
implementation PR, not a separate recovery artifact. The trusted wrapper opens
an ordinary **non-draft PR against main**, using the issue's real title, one
intentional `Closes #issue` link, acceptance and continuation context, and the
parsed `Worker: opencode-free-model-factory-N` producer line. Copied issue
context cannot introduce extra closure directives. Existing custom PR bodies
and titles are preserved.

## Principles of Parallel-Friendly Engineering

1. Independent work should be independently writable. When independent
   workers repeatedly collide on a resource, first question why that
   resource needs to be shared before building infrastructure to coordinate
   access to it.
2. Centralized discovery does not require centralized authorship. Prefer
   elimination, derivation, co-location and independently owned
   declarations over shared mutable registries.
3. Every fact has one authoritative owner. Other representations are
   projections, not competing sources of authority.
4. Preserve contributions, not stale snapshots. Integrate the changes a
   worker made without implicitly reversing unrelated work delivered by
   others.
5. Serialize correctness dependencies, not administrative conventions.
   Independent work should proceed concurrently wherever correctness
   permits.
6. Validation cost should be proportional to change impact. Preserve
   correctness guarantees while eliminating redundant validation and
   unnecessary infrastructure coupling.
7. Decompose work by independence as well as size. A collection of small
   competing tasks is not necessarily more efficient than a smaller
   collection of independently deliverable tasks.
8. Policies should enforce outcomes, not incidental mechanisms. Regularly
   examine whether a safeguard still achieves its original purpose through
   the simplest available means.
9. Operational constraints must be observable. Intentional throttling,
   exhausted capacity, healthy inactivity and genuine failure should be
   distinguishable.
10. The correct path should be the easiest path. Prefer architecture that
    naturally guides independent workers toward correct outcomes over
    increasingly elaborate instructions and repair mechanisms.

Measure of success: delivered, correct software — not the volume of
activity required to produce it.

Checkpoint snapshots are the first worked application (principles 4, and
1/3/10): a checkpoint publishes the worker's contributions — only the paths
it changed versus its merge-base with current main, applied onto canonical
current main — never a stale whole-tree snapshot that would reverse
deletions and edits others delivered after dispatch.

The trusted wrapper stages the writer, handoff helper and review controller
(with its dependencies) from `main` before loading model-editable PR code. It
uses a private Git index, commits and pushes snapshots every 45 seconds, and
flushes synchronously on finalization or handled signals. Each snapshot is
a changed-paths-only patch: the private index is seeded from canonical
current `origin/main` (fetched first; a fetch failure fails closed, because
publishing from a stale local seed could resurrect main-side deletions)
and only paths changed versus the worker's merge-base with current main
are applied — tracked changes plus non-ignored new files — so untouched
paths always carry canonical main bytes and files deleted on main cannot
reappear. There is no currency check: a snapshot publishes from any base,
because paths the worker never touched are never carried in the patch, so
a stale base cannot resurrect anything. At high merge velocity a base goes
stale within minutes; refusing to publish until it is current would only
manufacture pointless repeat activity through refusals and force pointless rebases (principles 1/4/10).
Conflicts on files both sides touched still surface honestly at merge and
PR-head advancement, which keep their existing guards. The writer never
rebases silently. A path the worker and main both deleted is absent from
the seed and the worktree alike and is skipped as a no-op (it is already
in its end state); a worker deletion of a path main still has is staged
as a deletion from the seeded index. Nested lockfiles
below the repo root (`package-lock.json`, `pnpm-lock.yaml`) are never swept
in. The trusted writer independently excludes conventional transient paths
at any level: `target`, `node_modules`, `.pnpm-store`,
`.opencode-tools/pnpm-store`, `.vitest-reports`, `playwright-report`,
`test-results`, and `.opencode_logs`.
These names are reserved for generated data; existing base entries stay intact.
Agent ignore-file edits cannot enable staging these paths. If new local commit
ancestry changes reserved paths, the writer refuses the push and leaves local
work untouched rather than publishing those objects. This does not rewrite
historical checkpoints or replace final-delivery validation.
Publication retries even without another edit. Git and PR publication are
wrapper behavior, independent of model cooperation. The model's index and HEAD
are untouched during execution.

New issue branches identify original issue, model and run:
`factory/work-checkpoints/issue-4853/kilo-auto-free/43724877464`.
Full model/runtime identity, original issue, source branch and initial base are
commit trailers. Legacy run-only refs and old checkpoint messages remain
readable. Origin discovery walks at most 200 ancestors and fails closed; normal
commits from a subsequent agent do not make the branch disposable.

For an assigned PR repair, the live writer fast-forwards the existing PR branch
and the per-attempt tracking ref **atomically**. Ownership and the canonical
source run are checked before writes; no force push or competing side PR is
used. Legacy unintegrated saved refs remain linked from the original PR for
explicit reconciliation without overwriting a newer owner's work.

Finalization adopts persisted ancestry before overlap detection, retaining the
initial base for full-attempt validation. Before moving HEAD to the saved tree,
it refreshes main-side changed paths that the worker left untouched; actual
local edits and untracked additions are preserved. A mixed reset alone would
turn newer main bytes into apparent worker reversions on the next `git add -A`.
It does not reapply an already-saved patch or create another implementation PR. Focused checks and ordinary commits
continue on this same branch. Failed checks retain code and remain failures;
publishing saved code is never evidence of validated delivery or approval.
Normal product CI, independent review and required checks for merging remain authoritative.

## Ownership and continuation

The actual numbered factory from the canonical source run owns the work PR
while its source assignment remains active. Exact contributed heads are recorded
through the trusted review controller. When execution ends, incomplete work is
cleared (given `factory:changes-requested` + `factory:unowned`), with the linked
issue unclaimed too. Successfully checked work hands off at `factory:review`.
Any eligible factory or interactive agent can claim, check and complete the same
PR/branch. There is no durable model affinity.

`factory-checkpoint-reconcile.yml` runs from trusted main on source completion,
hourly and on manual run selection. It reads GitHub objects without executing
saved source. It repairs publication after hard cancellation, preserving live
claims and resumed owners/stages. An unchanged old run cannot reset later work.
No system can preserve edits after the last snapshot if its runner is destroyed.

## Retention and outcome evidence

Reporting distinguishes saved code, published work PR and current-commit validated
delivery. A failed/canceled worker remains failed even when its code is saved.
There is no age-based deletion. Open canonical PR branches are never deleted as
disposable snapshots. Tracking refs can retire only after the source completes,
no live owner/hold remains and every changed path's bytes and mode (including
deletions) are proven incorporated. Closed or unintegrated work is retained;
ordinary subsequent commits and moved refs are preserved.

### Preview the closed-job retention rule

Run `baste checkpoint-cleanup --repo OWNER/REPO --dry-run` for a read-only
inventory. It reports counts by reason and each candidate ref with its exact
commit. A candidate must be a recognized writer checkpoint, its issue or PR
must be closed (merged PRs count), no open PR may use that branch, and the
named trusted same-repository worker run must have completed. The command
refuses incomplete inventory instead of printing a partial plan. Neither the
command nor this change deletes branches or schedules cleanup. A preview is
not authority to delete later: any future deletion must recheck eligibility
and be conditional on the observed SHA.
