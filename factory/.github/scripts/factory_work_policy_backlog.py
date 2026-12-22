"""Worker WIP and completion backlog counting for the factory work policy."""
from __future__ import annotations
import os
from collections.abc import Iterable, Mapping
from typing import Any

from factory_work_policy_base import (
    BLOCKED_LABELS,
    FACTORY_REVIEW_BACKLOG_LIMIT,
    NoDiffAttempt,
    is_factory_managed_pr,
    item_is_unowned,
    linked_issue_from_pr,
    labels_of,
    owner_of,
    pr_is_conflicted,
    stage_of,
)
from factory_work_policy_priority import OVERRIDE_LABEL
from factory_issue_intake_guard import sliced_issue
import factory_issue_pr_guard as issue_pr_guard

LOOP_HOLD_KEY = 'factoryLoopHold'
LOOP_HOLDS = frozenset({'held: loop-parked', 'held: looping'})
PARKED_LIMIT_ENV = 'FACTORY_PARKED_PR_LIMIT'


def matching_pr_no_diff_attempts(
    attempts: Iterable[NoDiffAttempt],
    *,
    pr_number: int,
    head_sha: str,
    stage: str | None,
    conflicted: bool,
) -> int:
    """Count no-diff retries that still apply to this exact PR generation.

    Only trusted markers pinned to the current head and conflict state count.
    A repair that persisted no changes consumes the same budget across the
    review/changes-requested handoff: a label flip is not new code. Other
    failures remain stage-scoped. A new push or conflict starts a fresh budget.
    Unscoped legacy PR markers do not suppress a known current generation.
    """
    current_sha = head_sha.strip().lower()
    if not current_sha:
        return 0
    count = 0
    for attempt in attempts:
        if attempt.kind != 'pr' or attempt.number != pr_number:
            continue
        if not attempt.sha or attempt.sha != current_sha:
            continue
        if attempt.stage is None:
            continue
        if attempt.stage != stage and not (
            attempt.reason == 'repair-no-persisted-change-handoff'
            and {attempt.stage, stage} <= {'factory:review', 'factory:changes-requested'}
        ):
            continue
        if attempt.conflicted is None or attempt.conflicted != conflicted:
            continue
        count += 1
    return count


def pr_suppresses_issue_candidate(pr: dict[str, Any], issue_map: dict[int, dict[str, Any]]) -> bool:
    """Return whether an open PR is canonical work for its issue.

    Any open PR that claims an issue — a ``factory/<worker>-<issue>-...``
    branch, an explicit ``Closes #N``/``Fixes #N``/``Resolves #N`` reference
    in its body, or a ``Fix #N`` title — owns that issue regardless of author
    or branch naming. Once canonical work exists, the issue must not become
    fresh implementation work again for any reason. Closing or explicitly
    superseding the PR releases the issue. Urgency changes ranking, never
    canonical PR identity.

    Factory provenance is intentionally NOT required here: a manually opened
    ``local/*`` (or any other) PR that explicitly closes an issue is the same
    canonical implementation candidate and must suppress duplicate factory
    intake (#2164). Draft PRs still claim identity for the same fail-closed
    reason; the issue re-enters fresh implementation only when the PR is
    actually closed or superseded.
    """
    del issue_map  # Kept in the signature for compatibility with existing callers.
    return (
        str(pr.get('state') or 'OPEN').upper() == 'OPEN'
        and linked_issue_from_pr(pr) is not None
    )


def suppressing_issue_numbers(
    prs: Iterable[Mapping[str, Any]], issue_map: Mapping[int, dict[str, Any]],
    exempt: set[int] = frozenset(),
) -> set[int]:
    """Issues an open PR claims in full; ``exempt`` drops only broad checkpoint/reference claims."""
    broad = {issue for pr in prs if (issue := issue_pr_guard.whole_issue_claims(pr)) is not None} - exempt
    narrow = {linked for pr in prs
              if (linked := linked_issue_from_pr(dict(pr))) is not None
              and pr_suppresses_issue_candidate(dict(pr), dict(issue_map))}
    return broad | narrow


def loop_held(pr: dict[str, Any]) -> bool:
    """Whether the loop breaker holds this PR; it waits on a person, not the fleet."""
    return pr.get(LOOP_HOLD_KEY) in LOOP_HOLDS


def parked_pr_limit(review_backlog_limit: int = FACTORY_REVIEW_BACKLOG_LIMIT) -> int:
    """How many loop-held PRs may sit open before new issue intake stops.

    ``FACTORY_PARKED_PR_LIMIT`` in the job environment overrides the default of
    twice the review backlog limit.
    """
    raw = os.environ.get(PARKED_LIMIT_ENV, '').strip()
    if raw.isdecimal() and int(raw) > 0:
        return int(raw)
    return 2 * max(1, int(review_backlog_limit))


def factory_parked_count(prs: Iterable[dict[str, Any]]) -> int:
    """Count open factory PRs the loop breaker holds (parked or looping)."""
    return sum(1 for pr in prs if loop_held(pr) and _open_factory_pr(pr))


def intake_backlog_count(
    prs: Iterable[dict[str, Any]],
    review_backlog_limit: int = FACTORY_REVIEW_BACKLOG_LIMIT,
) -> int:
    """The completion backlog that gates new issue intake.

    Loop-held PRs do not count: no worker can drain them, so counting them
    deadlocked intake on 2026-11-25. Once the parked cap is reached,
    the backlog reads as saturated so the factory stops opening new PRs.
    """
    rows = list(prs)
    count = factory_review_backlog_count(rows)
    if factory_parked_count(rows) >= parked_pr_limit(review_backlog_limit):
        return max(count, int(review_backlog_limit))
    return count


def _open_factory_pr(pr: dict[str, Any]) -> bool:
    if str(pr.get('state') or 'OPEN').upper() != 'OPEN' or pr.get('isDraft'):
        return False
    return is_factory_managed_pr(pr) and 'factory:ready' not in labels_of(pr)


def issue_bypasses_wip_limit(
    issue: dict[str, Any],
    *,
    review_backlog_saturated: bool = False,
) -> bool:
    """Keep genuinely urgent product defects executable while worker WIP is saturated.

    Urgent defects (main-breakage, user-reported bugs, P0/critical) bypass only
    the worker WIP gate (>=5 leased PRs). When review_backlog_saturated is set,
    end-to-end backpressure takes over: user-reported bugs and P0 issues must
    wait like everything else so the fleet drains existing completion-stage PRs
    instead of manufacturing unbounded new intake. Only main-breakage keeps
    opening new work without a reserve once the review backlog is saturated.
    The bounded urgent reserve is evaluated separately on the full queue.
    """
    labels = labels_of(issue)
    if OVERRIDE_LABEL in labels:
        return True
    if review_backlog_saturated:
        return 'main-breakage' in labels
    return (
        'main-breakage' in labels
        or ('user-reported' in labels and 'bug' in labels)
        or 'priority:P0' in labels
        or 'ralph-priority:critical' in labels
    )


def needs_urgent_reserve(issue: dict[str, Any]) -> bool:
    """Existing urgent WIP exemptions, excluding unconditional owner/main exceptions."""
    return issue_bypasses_wip_limit(issue) and not issue_bypasses_wip_limit(
        issue, review_backlog_saturated=True
    )


def urgent_reserve_available(
    issues: Iterable[dict[str, Any]], prs: Iterable[dict[str, Any]]
) -> bool:
    """One overflow opportunity; keep it occupied until the urgent work closes.

    A live claim, or any open urgent PR including a draft/partial/blocked PR,
    occupies the reserve. This prevents replacing stalled urgent work with an
    ever-growing pile of new urgent PRs. Owner-directed incidents and overrides
    retain their separate existing policy.
    """
    urgent = {
        int(issue['number']): issue for issue in issues
        if str(issue.get('state') or 'OPEN').upper() == 'OPEN'
        and needs_urgent_reserve(issue)
    }
    if any(not item_is_unowned(labels_of(issue)) for issue in urgent.values()):
        return False
    for pr in prs:
        if str(pr.get('state') or 'OPEN').upper() != 'OPEN':
            continue
        if needs_urgent_reserve(pr) or linked_issue_from_pr(pr) in urgent or sliced_issue(pr) in urgent:
            return False
    return True


def factory_review_backlog_count(prs: Iterable[dict[str, Any]]) -> int:
    """Count factory PRs waiting in completion stages.

    Owned and unowned review/ci/changes-requested PRs both consume fleet time
    before merge. Counting only unowned PRs under-reported pressure when
    reviewers held leases, so intake kept opening work while promotion stalled
    (incident #2309). Clean ready PRs remain excluded: the merge drain owns them.
    """
    return sum(1 for pr in prs if in_completion_backlog(pr))


def in_completion_backlog(pr: dict[str, Any]) -> bool:
    """Whether a PR counts toward ``FACTORY_REVIEW_BACKLOG_LIMIT``."""
    if str(pr.get('state') or 'OPEN').upper() != 'OPEN' or pr.get('isDraft') or loop_held(pr):
        return False
    labels = labels_of(pr)
    if not is_factory_managed_pr(pr):
        return False
    if labels & BLOCKED_LABELS:
        return False
    if 'factory:ready' in labels:
        return pr_is_conflicted(pr)
    return stage_of(labels) in ('factory:review', 'factory:ci', 'factory:changes-requested')


def completion_action_for(stage: str | None, conflicted: bool) -> str | None:
    """The completion action a PR in this stage needs (merge conflicts first)."""
    if conflicted:
        return 'merge-conflict'
    return {
        'factory:ci': 'ci-repair',
        'factory:changes-requested': 'review-findings',
        'factory:review': 'review',
    }.get(stage or '')


def completion_backlog(prs: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """The PRs behind ``factory_review_backlog_count``, each with the action it needs.

    ``owner`` is the factory owner label (``factory:unowned`` when a worker
    may take it). Read-only: assignment still goes through the controller.
    """
    backlog: list[dict[str, Any]] = []
    for pr in prs:
        if not in_completion_backlog(pr):
            continue
        labels = labels_of(pr)
        stage = stage_of(labels)
        conflicted = pr_is_conflicted(pr)
        backlog.append({
            'number': int(pr['number']),
            'title': str(pr.get('title') or ''),
            'stage': stage,
            'owner': owner_of(labels),
            'conflicted': conflicted,
            'action': completion_action_for(stage, conflicted),
        })
    return backlog


def factory_ready_count(prs: Iterable[dict[str, Any]]) -> int:
    """Count open factory PRs parked at the factory:ready merge gate.

    Neither the worker WIP counter nor the review-backlog counter sees ready
    PRs because they consume no lease and wait outside the completion stages.
    During a red-main pause that pile can grow unbounded, so this aggregate
    exposes it for callers reporting end-to-end backpressure health.
    """
    count = 0
    for pr in prs:
        if str(pr.get('state') or 'OPEN').upper() != 'OPEN' or pr.get('isDraft'):
            continue
        labels = labels_of(pr)
        if not is_factory_managed_pr(pr):
            continue
        if labels & BLOCKED_LABELS:
            continue
        if 'factory:ready' in labels:
            count += 1
    return count


def factory_pr_wip_count(prs: Iterable[dict[str, Any]]) -> int:
    """Count factory PRs that currently consume a worker lease.

    Queue depth is not worker WIP. Unowned PRs waiting for a reviewer and PRs in
    factory:ready waiting for the merge drain consume no fixed-model worker
    capacity, so they must not shut off issue intake merely by existing.
    """
    count = 0
    for pr in prs:
        if str(pr.get('state') or 'OPEN').upper() != 'OPEN' or pr.get('isDraft'):
            continue
        labels = labels_of(pr)
        if not is_factory_managed_pr(pr):
            continue
        if 'factory:ready' in labels or labels & BLOCKED_LABELS or loop_held(pr):
            continue
        owner = owner_of(labels)
        if owner not in (None, 'factory:unowned'):
            count += 1
    return count


# Action classes the fleet demonstrably completes at very different rates.
# Budgets count active leases per class instead of one global lease count.
WIP_ACTION_CLASSES = ('implement', 'review', 'findings', 'repair')


def action_class_for(labels: Iterable[str], *, conflicted: bool = False) -> str | None:
    """The WIP action class of an issue or pull request, or None when it holds no budget.

    ``factory:building`` is implementation; the completion stages reuse the
    canonical completion action so the policy and the planner cannot drift.
    """
    current = stage_of(labels)
    if current == 'factory:building':
        return 'implement'
    if current in (None, 'factory:ready'):
        return None
    return {
        'review': 'review',
        'review-findings': 'findings',
        'ci-repair': 'repair',
        'merge-conflict': 'repair',
    }.get(completion_action_for(current, conflicted) or '')


def action_wip_counts(
    issues: Iterable[dict[str, Any]],
    prs: Iterable[dict[str, Any]],
) -> dict[str, int]:
    """Active leases per action class, the unit each per-action budget limits.

    Only actively owned, open, unblocked items count: an unowned PR waiting for
    a reviewer or a loop-held PR consumes no worker, so it must not spend the
    budget the fleet needs to start that action.
    """
    counts = dict.fromkeys(WIP_ACTION_CLASSES, 0)
    for issue in issues:
        if str(issue.get('state') or 'OPEN').upper() != 'OPEN' or issue.get('isDraft'):
            continue
        labels = set(labels_of(issue))
        if labels & BLOCKED_LABELS or loop_held(issue) or item_is_unowned(labels):
            continue
        if action_class_for(labels) == 'implement':
            counts['implement'] += 1
    for pr in prs:
        if str(pr.get('state') or 'OPEN').upper() != 'OPEN' or pr.get('isDraft'):
            continue
        if not is_factory_managed_pr(pr):
            continue
        labels = set(labels_of(pr))
        if labels & BLOCKED_LABELS or 'factory:ready' in labels or loop_held(pr):
            continue
        if item_is_unowned(labels):
            continue
        action_class = action_class_for(labels, conflicted=pr_is_conflicted(pr))
        if action_class is not None:
            counts[action_class] += 1
    return counts
