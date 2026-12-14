"""One live PR per issue: choose the one the stage machine should advance.

A self-heal retry or a superseding attempt can leave an older PR open beside a
fresh one. That is a duplicate, not a dispatch error: this module picks one
deterministically so one issue can never abort a whole scheduling pass.

The rule (also used when the duplicate sweep closes the others):

1. A PR the factory is actively working -- a factory owner label other than
   ``factory:unowned`` -- wins. The worker already advancing it owns the next
   step, and starting a second one would duplicate work.
2. Otherwise a PR nobody holds beats a PR held by an outside ``agent:*``
   worker: the stage machine can actually advance the former.
3. Within the winning tier the most recently updated PR wins; a pushed head
   bumps ``updatedAt``. Ties fall back to ``createdAt`` and then the higher PR
   number, so the same snapshot always selects the same PR.

Ignored duplicates are left for ``factory_self_heal_duplicates``, which comments
first and closes them with the branch kept. This module never mutates GitHub and
never raises for a surprising shape: an unreadable timestamp or label simply
ranks last.
"""

from __future__ import annotations

import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from factory_work_policy_base import agent_hold, labels_of, owner_of
from factory_work_policy_priority import parse_time


@dataclass(frozen=True)
class DuplicateSelection:
    """The PR a targeted dispatch advances, plus the duplicates it ignores."""

    issue: int
    picked: int
    ignored: tuple[int, ...]
    reason: str

    def as_dict(self) -> dict[str, object]:
        """JSON form for the dispatcher pass summary."""
        return {
            "issue": self.issue,
            "picked": self.picked,
            "ignored": list(self.ignored),
            "reason": self.reason,
        }


def _number(pr: Mapping[str, Any]) -> int:
    return int(pr.get("number") or 0)


def _lease_owner(pr: Mapping[str, Any]) -> str:
    owner = owner_of(labels_of(dict(pr)))
    return "" if owner in (None, "factory:unowned") else owner


def _timestamp(pr: Mapping[str, Any], *keys: str) -> float:
    for key in keys:
        value = pr.get(key)
        if isinstance(value, str) and value.strip():
            return parse_time(value)
    return 0.0


def _recency(pr: Mapping[str, Any]) -> tuple[float, float, int]:
    """Most recent head update first; ties are deterministic."""
    return (
        _timestamp(pr, "updatedAt", "updated_at"),
        _timestamp(pr, "createdAt", "created_at"),
        _number(pr),
    )


def select(prs: Iterable[Mapping[str, Any]], issue: int) -> DuplicateSelection:
    """Pick the canonical open PR for ``issue`` from two or more candidates.

    The caller passes only open PRs that already claim the issue. The returned
    selection names every ignored duplicate so the dispatcher log and its JSON
    result can explain the decision instead of silently dropping one.
    """
    rows = [dict(pr) for pr in prs if _number(pr)]
    if not rows:
        raise ValueError("a duplicate selection needs at least one open PR")
    leased = [row for row in rows if _lease_owner(row)]
    unheld = [row for row in rows if not _lease_owner(row) and not agent_hold(labels_of(row))]
    pool = leased or unheld or rows
    picked = max(pool, key=_recency)
    picked_number = _number(picked)
    ignored = tuple(sorted(_number(row) for row in rows if _number(row) != picked_number))
    if leased:
        reason = f"actively leased by {_lease_owner(picked)}"
        if len(leased) > 1:
            reason += f"; most recently updated of {len(leased)} leased PRs"
    elif unheld:
        reason = "most recently updated; no PR is leased"
    else:
        reason = "most recently updated; every PR is held by an outside agent"
    return DuplicateSelection(
        issue=int(issue), picked=picked_number, ignored=ignored, reason=reason
    )


def describe(selection: DuplicateSelection) -> str:
    """One operator-facing line naming the pick and every ignored duplicate."""
    ignored = ", ".join(f"#{number}" for number in selection.ignored) or "none"
    return (
        f"issue #{selection.issue} has multiple open PRs; advancing "
        f"#{selection.picked} ({selection.reason}); ignoring duplicate(s) {ignored}. "
        "The duplicate self-heal sweep comments on and closes them, keeping their branches."
    )


def resolve_target(
    target: tuple[str, int], linked: Iterable[Mapping[str, Any]]
) -> tuple[str, int]:
    """Resolve an ``issue:N`` wakeup to the one canonical PR, never aborting.

    Zero or one claiming PR keeps the previous behaviour exactly. Two or more
    are the duplicate shape that used to raise in ``assign_from_pool``; this
    records the deterministic pick and leaves the ignored duplicates to the
    self-heal sweep.
    """
    rows = [dict(pr) for pr in linked]
    if len(rows) > 1:
        selection = record(select(rows, target[1]))
        print(f"[factory-controller] {describe(selection)}", file=sys.stderr)
        return ("pr", selection.picked)
    if rows:
        return ("pr", int(rows[0]["number"]))
    return target


_LAST: DuplicateSelection | None = None


def reset() -> None:
    """Forget the previous pass's decision."""
    global _LAST
    _LAST = None


def record(selection: DuplicateSelection) -> DuplicateSelection:
    """Remember this pass's decision for the JSON summary."""
    global _LAST
    _LAST = selection
    return selection


def last() -> DuplicateSelection | None:
    """The decision this process made, if it resolved an issue target."""
    return _LAST
