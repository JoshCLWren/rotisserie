# Factory queue eligibility

Canonical reference for executable-eligibility and claim reconciliation across
the factory work-selection paths (issue #3039).

## Authoritative roles

| Selector | File | Serves | Owns fixed-model dispatch? |
|---|---|---|---|
| Fixed-model controller | `.github/scripts/factory-work-controller.py` (+ `factory_work_policy.py`) | Fixed-model factory workers (`factory:6`–`factory:79`) | **Yes — sole owner** |
| Ralph selector | `scripts/next_task.py` | Local/Ralph agents working the pending queue | No (advisory for its own queue) |
| Repository using Rotisserie | `.github/scripts/factory_rotisserie_adopter.py` | Read-only host-translation shadow of the same rules | No (never assigns work) |

The controller's dispatcher (`assign`, `reconcile`, `release`,
`conflict-recovery`, `stale`, `explain`) is the only path that may create a
fixed-model claim. `scripts/next_task.py` serves the separate local/Ralph
queue; it does not create fixed-model claims or query canonical PRs, Rotisserie
or the remote retry history. Both selectors share the *common* static rules,
but their final `eligible` fields answer different questions (here, eligible means an item may be picked up for work by that selector). The Rotisserie
repository using Rotisserie shares the common static rules but never assigns work. When the same
static inputs disagree, fix the shared module rather than duplicating rules.

For an **automated fixed-model assignment**, follow the controller verdict.
For a **local issue implementation**, use Ralph selection followed by the
local-factory claim procedure in
`.agents/skills/local-factory-next-task/SKILL.md`: verify live ownership,
open canonical PRs, dependencies and issue stage, then run `make start-task`
and atomically set `factory:local`. A remote failure to admit new issues does not by itself
prohibit an otherwise valid local claim.

## Shared semantics

The pure rules live in `scripts/factory_eligibility.py`. All three consumers
import that module; `factory_work_policy` re-exports only `is_manual_only`,
`is_acceptance_parent`, and `parse_declared_dependencies` for callers that
already hold the policy module. Agreement is pinned by
`tests/test_factory_eligibility.py`
(`test_selectors_agree_with_shared_semantics`) and
`tests/test_factory_rotisserie_adopter.py`
(`test_human_gate_uses_the_structured_manual_only_contract`).

Static exclusions, in evaluation order:

1. Not open.
2. Non-executable product numbers (registry, watchdog, protected set).
3. `epic` / `prd` labels, or a body-declared product-acceptance parent
   (acceptance language **plus** a checkbox child graph; either half alone
   stays executable).
4. The structured manual-only directive (see below).
5. Blocked labels (`factory:blocked`, `ralph-status:blocked`, `wontfix`,
   `invalid`, `duplicate`).
6. Terminal labels (`ralph-status:done`, `factory:ready`).
7. An active factory claim (`factory:<worker>` / `factory:local`).
8. Unresolved explicit dependencies (declared target still open).
9. An open canonical PR already owning the issue (controller only).

Ordinary no-diff retries do not suppress an issue (#90): a model that finds no
change does not cap the issue's future attempts. A recorded nontransient failed
issue handoff without persisted work spends the configured rolling retry budget;
when it is exhausted the issue waits for coordinator attention. Provider/model
unavailability, quota, throttle, environment or control-plane failures and
transient interruptions do not spend this budget. Fresh issue admission requires
readable retry history, including an explicitly issue-only selector; unknown
history holds issues rather than pretending the count is zero.

An issue that passes the common static checks may still fail either selector's
additional required checks. `factory:unowned` means no active factory owner, not that
all assignment required checks have passed.

## One live PR per issue

The factory never starts a second whole-issue attempt. Admission treats an open
PR that closes, references (`Refs #N`), or is branched for the issue -- a
`factory/` branch, a `factory/work-checkpoints/issue-N/` checkpoint, or an
`issue-N-*` hand-named branch -- as a live claim, so the issue is not offered
for implementation. The worker claim guard (`issue_has_open_factory_pr` in
`free-model-factory-worker-primitives.sh`) applies the same rule before a
worker starts, and the checkpoint publish path uses
`factory_issue_pr_guard.rival_pr` before opening a PR.

A `Part of #N` slice is deliberately not a whole-issue claim: the remaining
work stays eligible and the merged slice becomes implementation context. If two
whole-issue PRs do exist anyway (an outside worker started one despite the
labels), the dispatcher advances one deterministically -- an actively claimed PR
wins, otherwise the most recently updated -- and records the ignored duplicate
in its log and JSON. The duplicate self-heal periodic check-and-cleanup pass then comments on each
ignored duplicate, closes it as superseded by the kept PR, and keeps its branch;
a held duplicate is never closed and waits for its claim to be cleared.

Known blind spot: an outside worker that claims an issue only in a comment or
with an arbitrary branch name that mentions neither the issue number nor a
closing/reference keyword is invisible until it opens the PR. The PR-open guard
catches that race at publish time; a claim that never reaches GitHub cannot be
seen by any local check.

## Manual-only directive contract

Autonomous execution is excluded by either of these standalone lines, outside
fenced code blocks and inline code spans:

```html
<!-- factory-execution:manual-only -->
```

```text
manual-only
```

Raw substring matching is not the contract. Merely discussing the marker in
prose, or quoting it in code (backticks, fenced blocks), never excludes an
issue — that brittleness caused the Factory-41 misread on #3039, where
release-note prose mentioning the marker was mistaken for the directive. To
mention the marker without triggering exclusion, wrap it in code spans or
place it inside a sentence.

One deliberate exception: `factory_post_merge_closure.py` keeps the broader
substring guard. That path decides whether merge automation may *close* an
issue, so it stays maximally conservative and never becomes more permissive
than the execution contract. Do not tighten it to the structured rule without
a separate decision.

## `ralph-task` / `ralph-status:pending` scope

These two labels are **Ralph-selector metadata, not universal execution
metadata**. `scripts/next_task.py` requires them because it serves the local
Ralph queue. The fixed-model controller never requires them and selects on
factory labels instead. An issue without `ralph-task` can be perfectly
eligible for fixed-model dispatch while being invisible to `next_task`, and
that is by design.

## Comment trust

Marker trust is not an eligibility rule. `factory_work_policy.comment_is_trusted`
is the single required check used by every claim-activity, no-diff, and penalty-point reset scan:
it accepts a trusted `OWNER`/`MEMBER`/`COLLABORATOR` association **or** a
workflow-posted comment (`performed_via_github_app.slug == github-actions`),
matching [`FACTORY_GITHUB_VISIBILITY.md`](FACTORY_GITHUB_VISIBILITY.md). Nothing
in `scripts/factory_eligibility.py` reads comment provenance; eligibility reads
issue state, labels, and body only.

## Retry-history reads during dispatch

Each serialized dispatcher assignment step creates a new runner-local retry-history
snapshot. The first assignment reads every page in the existing rolling window;
later assignments fully paginate updates since the preceding query **started**, with
a one-second overlap, and merge changed comment bodies by GitHub comment ID. The
same trusted-marker parser and retry limits consume the refreshed rows. Failed
reads never return stale cached evidence. Other callers keep their ordinary full
reads, and the next dispatch pass starts with a new snapshot.

Ownership, leases, dependencies, contributor exclusions and current-commit reads are
not cached. A deleted comment can remain conservatively counted until the next
pass; an edited comment is refreshed in the current pass. Snapshots are also
discarded after an hour or when their repository/window metadata does not match.
The `attempt-history` log records `source`, `pages_read`, `comments` and
`full_history_pages`, so real dispatches can demonstrate reduced reads without
changing quota reserves or inferring savings from elapsed time.

## Review of the current commit retry cooling

A semantic review or repair that fails before producing a verdict leaves the PR
head unchanged. Trusted `factory-claim-released-v3` markers for those transient
reasons carry the current commit, stage and conflict state, and the dispatcher holds
the PR once `FACTORY_NO_DIFF_RETRY_LIMIT` of them share the current head and
stage. The hold starts at `FACTORY_REVIEW_FAILURE_COOLDOWN_SECONDS` and doubles
with each further failure up to six hours, so one unchanged head cannot consume
an unbounded series of workers and API calls. The first pass after the automatic pause
expires may assign the PR again, so a provider or model that recovers is used
without an owner relabeling anything. Evidence stops counting after
`FACTORY_NO_DIFF_RETRY_RESET_SECONDS`.

A genuinely new head never inherits the old evidence. Each marker pins the head
the worker compared, so a head-change diagnosis recorded at the previous head
cannot suppress the new one, while the same diagnosis reported against the
current head is an infrastructure failure and counts like any other transient
failure. Substantive no-change repairs are separate: they feed no-progress
retirement, not this automatic pause, and never become a penalty point for a bad review. The hold is
reported in the assignment trace and on the dispatcher's stderr as
`exact-head review retries cooling: …`, with the failure count and last reason.
Other PRs and other stages keep their own budgets, so one unhealthy PR never
throttles the repository.

## Work-conserving places for CI repair

Repair concurrency is derived each pass from the same queue snapshot the
dispatcher already read, not from a fixed count, and elastic repair capacity
must not starve other delivery work. Derivation order in
`factory_work_policy_wip.budgets` is explicit:

1. Main-breakage repairs claim first (existing priority category), bounded
   by the idle PR work-in-progress allowance, operator-ceiling headroom and review-cap
   hard-ceiling headroom.
2. Review, then findings, then normal implementation refill are guaranteed
   their waiting demand up to their existing caps
   (`factory_capacity_policy.guaranteed_lane_slots`). Main-breakage admission of new issues
   sits inside the implementation guarantee and ranks first there.
3. Normal repairs receive only the idle remainder after 1-2, bounded by the
   same ceiling and hard ceiling (`repair_worker_target`).

The idle PR work-in-progress allowance is `FACTORY_PR_WIP_LIMIT` minus factory PRs already claimed and
live (unexpired) external WIP in that snapshot, so no extra factory database read is needed. An empty
red queue derives zero places; a deep red queue with idle review, findings
and implementation demand derives up to the ceiling; when those lanes are
at their caps, normal repairs derive zero. The dispatcher re-pools per
assignment, so the derived limit binds across sequential claims in a tick.

`FACTORY_WIP_REPAIR` is that ceiling (default 8): the maximum concurrent
repairs, never a guarantee. Setting it lower is authoritative -- the
derived value never exceeds it -- and the review WIP limit
(`FACTORY_WIP_REVIEW`, default 8) is the hard sanity ceiling above even a
raised operator ceiling. Loop-held PRs and current-commit no-diff holds are
unchanged: held PRs do not count as waiting repairs and still create no
places. Within the derived places, ordering is the existing priority order,
so a main-breakage repair ranks ahead of normal repairs via its priority
lane; it does not bypass the ceiling.

Enforcement note: this derivation is the pass-level prefilter, the same
seam as every other per-action WIP cap (implement, review and findings
limits are also applied from the dispatch snapshot, then re-evaluated when
`assign_from_pool` re-lists issues and PRs for each assignment, so the
derived limit binds across sequential claims in a tick). The factory database claim
batch atomically re-validates the entry cap, external WIP and per-source
budgets against current rows; it does not re-derive per-action lane
budgets, which remain snapshot-derived exactly as the static caps were.

## Queue diagnostics

To ask why a specific issue is or is not eligible:

```bash
# Authoritative controller view (static verdict + live dynamic gates):
python3 .github/scripts/factory-work-controller.py explain --issue 3039
python3 .github/scripts/factory-work-controller.py explain --issue 3039 --json

# Local/Ralph queue view (shared static rules + Ralph metadata only):
python3 scripts/next_task.py explain 3039
```

Both commands are read-only and use `explain_issue_eligibility` for the inputs
they share. **Their top-level `eligible` values are not interchangeable**:
the controller also checks open canonical PRs, Rotisserie authorization,
and live dependency blockers; worker capacities
and some claim and penalty-point checks apply when it actually assigns work. The Ralph
report lists these omitted checks under `not_evaluated`. In particular,
`Ralph eligible: true` alongside `controller eligible: false` does not
automatically make the issue globally claimable or forbid a local session:
perform the live local contention checks and follow the local claim workflow.

Current owner labels and live issue/PR state determine active ownership.
Historical claim and claim-clearing comments and handoff notes are append-only audit
and handoff context, **not independent claims**. A previous claim with no
matching claim-clearing comment cannot override `factory:unowned` by itself.
If actual labels contradict each other or a claim appears stale, run the
controller's `reconcile` instead of hand-authoring claim-clearing comments; never
overwrite a foreign live owner.

### Split parents and replacement obligations

A validated split plan in the repository's trusted factory database makes the parent
an acceptance item, even before all children are created. A missing tracking
label, a large body, or another issue closing cannot make it fresh implementation.
The existing plan resumes instead of dispatching a second split.

The periodic check-and-cleanup pass checks persisted parent-child links against the planned identities.
A completed child satisfies its obligation. For a duplicate it follows the
unique trusted `duplicates` edge (child → canonical issue) to completion.
Retiring scope as not planned requires operator-recorded `supersedes` edges
(replacement → retired child); every replacement must finish. Open or unknown
targets, conflicting duplicates and cycles remain holds. Issue prose is not
transfer evidence. To undo the whole split, the repository owner must close
every child as not planned, without a replacement. Unverifiable cancellations
remain holds.

Child completion or cancellation does not close a parent. The independent
parent acceptance remains a separate decision; the periodic check-and-cleanup pass records the actual
GitHub closure reason after the parent closes.
