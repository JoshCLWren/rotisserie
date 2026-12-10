"""Capability-aware worker WIP budgets, one per action class.

The fleet completes actions at very different rates, so a single lease count
sizes them all as if they were equally achievable. These helpers turn the
counts in ``factory_work_policy_backlog`` into per-action budgets the candidate
builder and the issue explanation both read, so they cannot drift.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from factory_work_policy_backlog import action_class_for, action_wip_counts
from factory_work_policy_base import (
    FACTORY_WIP_FINDINGS,
    FACTORY_WIP_IMPLEMENT,
    FACTORY_WIP_REPAIR,
    FACTORY_WIP_REVIEW,
)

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


def resolve(overrides: Mapping[str, int] | None = None) -> dict[str, int]:
    """Effective per-action limits: registered defaults with any call overrides."""
    return {**DEFAULT_LIMITS, **(overrides or {})}


def budgets(
    issues: Iterable[dict[str, Any]],
    prs: Iterable[dict[str, Any]],
    limits: Mapping[str, int] | None = None,
) -> dict[str, dict[str, int | bool]]:
    """Count and limit active leases per action class.

    Returns:
        One row per action with ``count``, ``limit`` and ``full``.
    """
    counts = action_wip_counts(issues, prs)
    effective = resolve(limits)
    return {
        action: {
            'count': counts[action],
            'limit': effective[action],
            'full': counts[action] >= effective[action],
        }
        for action in WIP_ACTIONS
    }


def intake_saturated(action: dict[str, dict[str, int | bool]]) -> bool:
    """Whether implementation or review capacity is full for new issue intake."""
    return any(bool(action[name]['full']) for name in INTAKE_ACTIONS)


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
