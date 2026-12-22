"""Capability-aware worker WIP budgets, one per action class.

The fleet completes actions at very different rates, so a single lease count
sizes them all as if they were equally achievable. These helpers turn the
counts in ``factory_work_policy_backlog`` into per-action budgets the candidate
builder and the issue explanation both read, so they cannot drift.

Repair is work-conserving rather than fixed: its effective limit is derived
from the same snapshot the dispatcher already read -- how many PRs wait for a
repair lease plus how many PR-WIP slots are idle -- bounded by the operator
ceiling (``FACTORY_WIP_REPAIR``) and by the review cap as a hard ceiling.
Derivation order is explicit: main-breakage repairs claim first, then the
review, findings and implementation lanes are guaranteed their waiting
demand up to their caps, and normal repairs receive only the remainder.
See ``factory_capacity_policy.repair_worker_target`` and
``guaranteed_lane_slots``.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

import factory_issue_intake_guard as intake_guard

from factory_capacity_policy import guaranteed_lane_slots, repair_worker_target
from factory_work_policy_backlog import (
    action_class_for,
    action_wip_counts,
    factory_pr_wip_count,
    loop_held,
)
from factory_work_policy_base import (
    BLOCKED_LABELS,
    FACTORY_PR_WIP_LIMIT,
    FACTORY_WIP_FINDINGS,
    FACTORY_WIP_IMPLEMENT,
    FACTORY_WIP_REPAIR,
    FACTORY_WIP_REVIEW,
    is_factory_managed_pr,
    is_manual_only,
    item_is_unowned,
    labels_of,
    linked_issue_from_pr,
    pr_is_conflicted,
)
from factory_work_policy_priority import work_category

WIP_ACTIONS = ('implement', 'review', 'findings', 'repair')
DEFAULT_LIMITS = {
    'implement': FACTORY_WIP_IMPLEMENT,
    'review': FACTORY_WIP_REVIEW,
    'findings': FACTORY_WIP_FINDINGS,
    'repair': FACTORY_WIP_REPAIR,
}
# Only these two describe work the fleet can open new value with; a saturated
# repair lane must never stop new issue intake.
INTAKE_ACTIONS = ('implement', 'review')


@dataclass(frozen=True)
class Refusal:
    """One gate that dropped an otherwise eligible item, with that gate's numbers."""

    gate: str
    count: int = 0
    limit: int = 0
    prs: tuple[int, ...] = ()
    detail: str = ""


def hold_refusals(
    issue: dict[str, Any], prs: list[dict[str, Any]], slices: set[int], limit: int
) -> list[Refusal]:
    """The intake holds on this issue: an open partial PR, or a needed split."""
    if not intake_guard.held(issue, slices, limit=limit):
        return []
    number = int(issue['number'])
    found = []
    if number in slices:
        partial = sorted(int(pr['number']) for pr in prs
                         if str(pr.get('state') or 'OPEN').upper() == 'OPEN'
                         and intake_guard.sliced_issue(pr) == number)
        found.append(Refusal('partial-pr', prs=tuple(partial)))
    if reason := intake_guard.split_reason(issue, limit):
        found.append(Refusal('needs-split', detail=reason))
    if branch := intake_guard.dedicated_branch(issue):
        found.append(Refusal('dedicated-branch', detail=branch))
    return found


def budget_refusals(action: dict[str, dict[str, int | bool]], names: Iterable[str]) -> list[Refusal]:
    """A refusal for each named action class that is at its budget."""
    return [Refusal(f'{name}-budget', int(action[name]['count']), int(action[name]['limit']))
            for name in names if action[name]['full']]


def resolve(overrides: Mapping[str, int] | None = None) -> dict[str, int]:
    """Configured per-action caps: registered defaults with any call overrides.

    The ``repair`` entry is a ceiling on the derived limit, not the limit
    itself; see ``budgets``.
    """
    return {**DEFAULT_LIMITS, **(overrides or {})}


def _waiting_prs(
    prs: Iterable[dict[str, Any]],
    action: str,
) -> list[dict[str, Any]]:
    """Unowned PRs waiting for an ``action`` lease in this snapshot.

    Mirrors the active-lease exclusions in ``action_wip_counts``: only open,
    unblocked, unowned factory PRs count. Loop-held PRs are excluded -- the
    loop breaker holds them, so they must not manufacture slots for any lane.
    """
    waiting = []
    for pr in prs:
        if str(pr.get('state') or 'OPEN').upper() != 'OPEN' or pr.get('isDraft'):
            continue
        if not is_factory_managed_pr(pr) or loop_held(pr):
            continue
        labels = labels_of(pr)
        if labels & BLOCKED_LABELS or not item_is_unowned(labels):
            continue
        if action_class_for(labels, conflicted=pr_is_conflicted(pr)) == action:
            waiting.append(pr)
    return waiting


def waiting_repair_count(prs: Iterable[dict[str, Any]]) -> int:
    """PRs waiting for a repair lease in this snapshot (the red-queue depth)."""
    return len(_waiting_prs(prs, 'repair'))


def _main_breakage_repair_count(
    prs: list[dict[str, Any]],
    issue_map: Mapping[int, dict[str, Any]],
) -> int:
    """Waiting repairs in the main-breakage category (PR or linked-issue labels)."""
    count = 0
    for pr in _waiting_prs(prs, 'repair'):
        labels = labels_of(pr)
        linked = linked_issue_from_pr(pr)
        if linked is not None and linked in issue_map:
            labels |= labels_of(issue_map[linked])
        if work_category(labels, pull_request=True) == 'main-breakage':
            count += 1
    return count


def _waiting_implement_count(
    issues: list[dict[str, Any]],
    prs: list[dict[str, Any]],
) -> int:
    """Fresh implementation demand in this snapshot: unowned issues plus PRs.

    Issues already claimed by an open canonical PR do not count (the PR is
    the work). Exact per-candidate eligibility (dependencies, intake holds,
    retry history) still runs in the candidate builder; this count only
    sizes the guarantee subtracted before normal repairs.
    """
    suppressing = {
        linked
        for pr in prs
        if str(pr.get('state') or 'OPEN').upper() == 'OPEN'
        and (linked := linked_issue_from_pr(pr)) is not None
    }
    count = 0
    for issue in issues:
        if str(issue.get('state') or 'OPEN').upper() != 'OPEN' or issue.get('isDraft'):
            continue
        if int(issue['number']) in suppressing:
            continue
        labels = labels_of(issue)
        if labels & BLOCKED_LABELS or labels & {'epic', 'prd'}:
            continue
        if 'factory:ready' in labels or 'ralph-status:done' in labels:
            continue
        if loop_held(issue) or not item_is_unowned(labels):
            continue
        if is_manual_only(str(issue.get('body') or '')):
            continue
        count += 1
    return count + len(_waiting_prs(prs, 'implement'))


def budgets(
    issues: Iterable[dict[str, Any]],
    prs: Iterable[dict[str, Any]],
    limits: Mapping[str, int] | None = None,
    *,
    pr_wip_limit: int = FACTORY_PR_WIP_LIMIT,
    external_wip: int = 0,
    causes: dict[str, Refusal] | None = None,
) -> dict[str, dict[str, int | bool]]:
    """Count and limit active leases per action class.

    Every action but repair takes its configured cap directly. Repair's
    effective limit is derived over this same snapshot -- no extra store
    read is needed, the caller already fetched ``prs`` and ``external_wip``
    -- in explicit order:

    1. main-breakage repairs claim first (existing priority category),
       bounded by idle PR-WIP slots, the operator ceiling headroom and the
       review-cap hard-ceiling headroom;
    2. review, then findings, then implementation refill are guaranteed
       their waiting demand up to their existing caps
       (``guaranteed_lane_slots``; main-breakage intake sits inside the
       implementation guarantee and ranks first there);
    3. normal repairs receive only the idle remainder after 1-2, bounded by
       the same ceiling and hard-ceiling headroom.

    Idle PR-WIP slots are ``pr_wip_limit`` minus leased factory PRs and
    external WIP. Elastic repair capacity therefore expands only into
    capacity no higher-priority lane is waiting for.

    ``causes`` receives ``repair`` when a full repair lane is held by
    something other than its configured ceiling.

    Returns:
        One row per action with ``count``, ``limit`` and ``full``. The
        repair ``limit`` is the derived effective limit.
    """
    issue_rows = list(issues)
    pr_rows = list(prs)
    counts = action_wip_counts(issue_rows, pr_rows)
    effective = resolve(limits)
    idle_slots = max(0, pr_wip_limit - factory_pr_wip_count(pr_rows) - external_wip)
    active_repair = counts['repair']
    ceiling_room = max(0, effective['repair'] - active_repair)
    hard_room = max(0, effective['review'] - active_repair)
    issue_map = {int(issue['number']): issue for issue in issue_rows}
    waiting_repair = waiting_repair_count(pr_rows)
    main_breakage_repair = _main_breakage_repair_count(pr_rows, issue_map)
    main_breakage_slots = repair_worker_target(
        waiting_repair=main_breakage_repair,
        idle_slots=idle_slots,
        ceiling=ceiling_room,
        hard_ceiling=hard_room,
    )
    guaranteed = guaranteed_lane_slots(
        waiting_review=len(_waiting_prs(pr_rows, 'review')),
        review_cap=effective['review'],
        waiting_findings=len(_waiting_prs(pr_rows, 'findings')),
        findings_cap=effective['findings'],
        waiting_implement=_waiting_implement_count(issue_rows, pr_rows),
        implement_cap=effective['implement'],
    )
    normal_slots = repair_worker_target(
        waiting_repair=waiting_repair - main_breakage_repair,
        idle_slots=max(0, idle_slots - main_breakage_slots),
        ceiling=max(0, ceiling_room - main_breakage_slots),
        hard_ceiling=max(0, hard_room - main_breakage_slots),
        guaranteed_slots=guaranteed,
    )
    effective['repair'] = active_repair + main_breakage_slots + normal_slots
    # A derived limit below the ceiling is not the repair setting's doing: name what is.
    if causes is not None and not main_breakage_slots + normal_slots and ceiling_room:
        if not hard_room:
            causes['repair'] = Refusal('review-ceiling', active_repair, effective['review'])
        elif not idle_slots:
            open_work = factory_pr_wip_count(pr_rows) + external_wip
            causes['repair'] = Refusal('wip-limit', open_work, pr_wip_limit)
        elif not waiting_repair:
            causes['repair'] = Refusal('repair-loop-hold')
        else:
            causes['repair'] = Refusal('repair-reserved', guaranteed, idle_slots)
    return {
        action: {
            'count': counts[action],
            'limit': effective[action],
            'full': counts[action] >= effective[action],
        }
        for action in WIP_ACTIONS
    }


def over_budget(
    action: dict[str, dict[str, int | bool]],
    labels: Iterable[str],
    *,
    conflicted: bool = False,
) -> bool:
    """Whether this item's own action class is already at its budget."""
    action_class = action_class_for(labels, conflicted=conflicted)
    return action_class is not None and bool(action[action_class]['full'])


def gates(action: dict[str, dict[str, int | bool]]) -> dict[str, dict[str, int | bool]]:
    """The per-action counts, limits and saturation flags a report shows."""
    return {
        'action_wip': {name: row['count'] for name, row in action.items()},
        'action_wip_limits': {name: row['limit'] for name, row in action.items()},
        'action_wip_full': {name: row['full'] for name, row in action.items()},
    }


def candidate_over_budget(
    action: dict[str, dict[str, int | bool]],
    labels: Iterable[str],
    *,
    conflicted: bool,
    protected: bool,
) -> bool:
    """Whether a candidate must wait for its action class to drain."""
    return not protected and over_budget(action, labels, conflicted=conflicted)
