# Review and approval policy

**Owner decisions, 2026-12-31.** This is the canonical review/approval policy
for Rotisserie and its adopters. GitHub remains authoritative for source,
reviews, checks, merges, and deployment facts; labels are projections.

## Approval is PR-level and durable

- Approval is **PR-level**: once a PR is approved, it stands across later pushes,
  rebases, main syncs, conflict repairs, and CI repairs until an explicit later
  rejection reopens review. Preserve existing approval and review evidence; a
  new head does not automatically erase approval.
- **Any approval form counts**: a formal GitHub `APPROVED` review or an approval
  comment/receipt ending in `Verdict: approve` from the repository owner or the
  configured formal reviewer. Labels never grant approval.
- `RotisserieOven` and `JoshCLWren` may approve each other's PRs. When the
  author account is also the reviewer account, the factory seamlessly uses the
  configured alternate reviewer account to post the formal approval; do not
  block or escalate the collision.
- Required CI must be green for review and for merge. Never review red CI. As
  soon as a PR is approved or a reviewer's stated condition is satisfied with
  green required CI and mergeability, automerge immediately; do not add
  ceremony.

## Independence is best effort

Reviewer independence is checked against the **model/provider pair that made
the PR head or last repair**, not against every historical contributor. A
reviewer with a different model/provider pair is independent. If the maker or
last-repair pair cannot be identified, the reviewer is allowed; unknown
provenance is not a blocker. Do not compound earlier repairers into an
exclusion list that makes a repaired PR unreviewable.

## Findings, repairs, and same-head outcomes

- Actionable findings are preserved and remain blocking until fixed, shown
  obsolete by a specific later code change, or rebutted with concrete evidence,
  and until independently accepted. A later push does not silently clear earlier
  findings.
- If a review would approve once a minor repair/rebase/metadata/body correction
  is made, do not send the PR through another review loop: with green CI and no
  unresolved findings, automerge immediately.
- Do not automatically trigger a fresh independent review of an unchanged head.
  The board must not loop `changes-requested`/`review-findings` forever on
  metadata edits or body-only repairs; once repaired or satisfied, proceed to
  approval/automerge.
- Review and repair assignments/attempts are counted per PR for measurement.
  The owner is measuring fast approval/automerge behavior before deciding
  whether a PR that misses approval on the first or second attempt is closed,
  re-aged, or otherwise handled. Do not invent a closure/re-age threshold now.

## Provider availability is not engineering failure

HTTP 429, 402, quota/throttle, and model-unavailable outcomes are
provider/model health events only. They must not consume an engineering attempt,
repair cycle, PR penalty, or issue eligibility, and must not suppress the PR or
review process. Release the claim and use the existing provider health,
cooldown, backoff, and model-selection machinery.

## Local and manual reviews

Local and manual independent reviews are treated the same as remote reviews —
same independence, approval, CI, and automerge standards. The owner can turn
local/manual review on or off; it is not a separate ceremonial path or a
permanent substitute for autonomous delivery.
