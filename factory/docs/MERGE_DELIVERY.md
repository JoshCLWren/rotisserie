# Merge delivery policy

Factory merges preserve the product change, not the internal checkpoint. The
final main commit subject is the reviewed pull request title with its number,
and the body is the concise final-change summary plus PR and issue references.
Placeholder titles are refused instead of replaced with an invented summary;
checkpoint assignments, worker names, model names and claim details never enter
main history.

## Routes

- **Serialized runner that works through all ready PRs and worker-direct merge** use the canonical route in
  `.github/scripts/factory-canonical-merge-route.sh`. Its CLI path, its
  REST fallback and its workflow-capable-token retry all use the same message
  and configured method.
- **Automation specific to a repository using Rotisserie** that enables native auto-merge (for example a
  Dependabot or generated-artifact workflow) must request squash. Those routes
  inherit the repository's squash title and body settings, so they need the
  repository settings below.
- **Manual merges** use the repository's squash settings. There is no route
  that silently falls back to GitHub's default commit message.

## Pull request lifecycle

On every normal dispatcher pass before the scheduling inventory is captured,
`factory_empty_pr_reconcile.py reconcile` lists open pull requests and closes
any pull request proven to have zero changed files against its base. The
dispatcher revalidates the fresh pull request and its file list before closing,
posts a clear comment that there is no diff to review or merge, and leaves the
branch, worktree and commits untouched. Closing removes the pull request from
review, merge and active assignment matching. A pull request that becomes empty
after its base moves or after later commits leave no net change closes on the
same cadence. Pull requests with any changed file stay open, issues are never
touched, and already-closed pull requests are tolerated idempotently.

## Idle merge drain

For request reduction under #950, `factory_drain_idle.py` reads one live,
paginated open-PR inventory before the expensive review and recovery sweeps.
After a successful full pass, an unchanged idle inventory skips those sweeps
for at most 15 minutes. The existing Actions read-cache carries only its
fingerprint and timestamp between runs; the probe never accesses the factory
store. Cold, missing, corrupt, expired, cross-repository or different-runtime
memos require a full pass. Idle ticks do not renew the deadline.

Ready or approved factory PRs and attached native auto-merge
requests always run the full path, including held PRs that need auto-merge
disarmed. A changed PR timestamp, head, labels or base wakes maintenance,
including promotion of reviews missed by event delivery. Periodic maintenance
also retries CI recovery and approvals whose changes were absent from the
inventory. Unrelated nested repository metadata does not invalidate the memo.

The stranded-issue closure sweep and usage report still run every tick. Thus
a warm idle tick uses one request per open-PR page, the closure sweep's two
listings (plus any actual closure work), and the usage report's budget probe.
App-token setup and per-PR review, check and commit reads are skipped. A failed
inventory read stops the job. The memo grants no merge authority: live review,
lease, hold, exact-head CI, main-health and expected-head merge gates remain
unchanged. Production request-count observation for #950 remains separate.

## First-ready current-main race (opt-in)

Call the reusable drain with `current-head-race: true` to replace ordered
synthetic batches for this adopter. A ready PR starts racing once its latest
head contains current main, its checks pass, and its trusted independent
approval is valid. The later of approval and check completion establishes
readiness; older creation time breaks a tie only. Pending, held, conflicting,
or still-behind PRs do not block a ready candidate.

The drain never starts a merge preview in this mode. It acquires the existing
main-SHA merge claim only to land the winner, then rechecks authorization,
holds, main ancestry and the exact base and PR head. Ready behind candidates
instead use the existing bounded target-lease synchronization and expected-head
update before their normal PR CI. The drain does not wait on those checks and
a previous approval survives a routine sync.

On red main, only labeled `main-breakage` repairs enter this mode. A stale
ready repair can sync its own branch. A current repair needs successful
configured product workflows on its exact head and proof that the jobs red on
main actually passed, in addition to the normal PR checks; only missing verification is dispatched, and no pending workflow is
treated as green. Normal main-health rules and native repository protections
still apply. The default false keeps the existing preview/batch route for
other adopters. Adopt after the reusable workflow update has landed.

## Red-main repairs

A red default branch admits ready PRs carrying `main-breakage` on the direct
main-repair fast lane, still under every normal authorization, current-commit and
hold check. When no ready PR carries the label, an authorized ready candidate
without it may be preview-validated with a synthetic merged-tree CI run, and
only a green preview is landed. When opening or updating a PR intended to
repair red main, add `main-breakage` so it gets the direct fast lane and
priority instead of preview validation.

### Main-repair lifecycle

On red main, `factory_main_repair_owner.py` keeps one canonical repair issue
(`<!-- rotisserie:canonical-main-repair:v1 -->`) with the failing run links.
When the exact current `main` SHA is verified green by product CI, the
dispatcher and drain close that canonical issue with a comment linking the
green run and SHA. They also close competing open `main-breakage` issues and
open PRs labeled `main-breakage` or linked to the canonical issue, with a
"main is green, superseded" comment. The close applies even when a worker
claimed the item; branches, worktrees and claim history are left untouched.
Closing strips active `factory:` and `ralph-status:` labels and records
`ralph-status:done`. Red, pending and unverified main states close nothing,
and repeated healthy runs are idempotent and tolerate already-closed items.

### Production-deployment recovery

`factory_deploy_recovery.py` opens one managed production repair incident after
a failed deployment. When a later run proves the actual deployment and both
required production smoke probes passed, it closes that incident and any
competing open repair PRs linked to the incident or labeled `deploy-fix` for
the failure window, with a comment linking the successful run. Claimed repair
attempts are superseded too; their branches and claim history remain. Active
labels are cleaned up to `ralph-status:done`. Failed or unverified deployment
evidence never closes a repair.

### Bounded flake classification

Before a red `main` stops the lanes, the serialized drain classifies the newest
completed product-CI run on the exact `main` SHA. Never reason ad hoc that a red
tip is "probably pre-existing" or "baseline-only": the classification decides.

| Evidence on the newest failed run | Verdict | Lane action |
|---|---|---|
| First attempt, exactly one completed failed job | flake-suspect | request exactly ONE failed-job rerun, then wait |
| Several failed jobs | real break | stop, keep the repair lane |
| Second or later attempt still red | real break | stop, keep the repair lane |
| Unreadable job list, no failing job, or any uncertainty | real break | stop, keep the repair lane |

A rerun is pending, never green: merges stay closed until a later read sees the
rerun pass. A green rerun restores the normal lane; a red rerun is a real break
and is never rerun a second time. Report a stop with the run id, workflow and
failed job names quoted.

## Repository settings

For a squash-only repository using Rotisserie, set:

```text
allow_squash_merge: true
allow_merge_commit: false
allow_rebase_merge: false
squash_merge_commit_title: PR_TITLE
squash_merge_commit_message: PR_BODY
```

Read them back after changing them:

```sh
gh api repos/OWNER/REPO --jq '{
  allow_squash_merge,
  allow_merge_commit,
  allow_rebase_merge,
  squash_merge_commit_title,
  squash_merge_commit_message
}'
```

Repository settings protect manual and external routes. They do not replace
independent review, CI on the current commit, trusted authorization, serialized main
verification or post-merge acceptance.

## Other merge strategies

Squash is the default. A repository using Rotisserie that needs traditional merge commits sets the
repository variable `FACTORY_MERGE_METHOD=merge` and leaves merge commits
enabled. The canonical route still supplies the descriptive subject and body.
Rebase is rejected: it cannot carry one final descriptive message, and a
rebase-only repository using Rotisserie must use its own documented policy.

The configured method must be allowed by repository settings. The factory fails
closed when GitHub refuses the merge; it never retries with a different method.
