"""Requeue issues the migration lane parked after their migration PR closed.

The lane parks a waiting PR's linked issue together with the PR and releases it
only through that PR, and it reads open PRs only. A PR closed while it waited
(a park closure, a no-progress retirement, a person) left the issue blocked with
nothing to release it.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from typing import Any

WAIT_LABEL = "factory:migration-wait"
LANE_LABELS = frozenset(
    {
        WAIT_LABEL,
        "factory:building",
        "factory:review",
        "factory:changes-requested",
        "factory:ci",
        "factory:ready",
        "factory:blocked",
    }
)
OWNER_RE = re.compile(r"^factory:(?:unowned|local|[1-9][0-9]*)$")
ACTIVE_OWNER_RE = re.compile(r"^factory:(?:local|[1-9][0-9]*)$")
RALPH_STATUS_RE = re.compile(r"^ralph-status:")


def names(row: Mapping[str, Any]) -> set[str]:
    labels = row.get("labels")
    if not isinstance(labels, list):
        return set()
    return {
        str(label["name"]) if isinstance(label, Mapping) else str(label)
        for label in labels
        if (isinstance(label, Mapping) and label.get("name")) or isinstance(label, str)
    }


def requeued(current: set[str]) -> set[str]:
    kept = {
        label
        for label in current
        if label not in LANE_LABELS
        and not OWNER_RE.fullmatch(label)
        and not RALPH_STATUS_RE.match(label)
    }
    return kept | {"factory", "factory:unowned", "ralph-status:pending"}


def linked_issues(open_prs: Iterable[Mapping[str, Any]]) -> set[int]:
    from factory_merge_linkage import linkage

    found = set()
    for pr in open_prs:
        head = pr.get("head")
        branch = str(head.get("ref") or "") if isinstance(head, Mapping) else ""
        issue = linkage(branch, str(pr.get("body") or ""), str(pr.get("title") or "")).issue
        if issue:
            found.add(issue)
    return found


def release_orphaned_waits(
    *,
    waiting_issues: Iterable[Mapping[str, Any]],
    open_prs: Iterable[Mapping[str, Any]],
    replace_labels: Callable[[int, set[str]], None],
    dry_run: bool,
) -> list[int]:
    """Requeue each open waiting issue that no open PR links and no worker holds."""
    linked = linked_issues(open_prs)
    released = []
    for row in waiting_issues:
        number = row.get("number")
        labels = names(row)
        if (
            "pull_request" in row
            or not isinstance(number, int)
            or number in linked
            or WAIT_LABEL not in labels
            or any(ACTIVE_OWNER_RE.fullmatch(label) for label in labels)
        ):
            continue
        if not dry_run:
            replace_labels(number, requeued(labels))
        released.append(number)
    return sorted(released)
