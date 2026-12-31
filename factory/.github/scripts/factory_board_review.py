"""Review-state action selection for the local webhook board."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


def pr_action(
    item: Mapping[str, Any], checks: Mapping[str, str], *, repair_attempted: bool = False
) -> str | None:
    """What a pull request needs now, or None when it needs nobody.

    A changes-requested verdict at the current head asks for one repair job.
    Once a repair job has been attempted at this head (including a body-only
    or metadata correction that produced no new commit), do not loop it back
    into review-findings and do not trigger a fresh independent review of the
    unchanged head. The PR waits for approval/automerge or operator action.
    """
    if item["draft"]:
        return None
    if item["conflict"]:
        return "merge-conflict"
    states = set(checks.values())
    if "failed" in states:
        return "ci-repair"
    if item["verdict"] == "changes-requested" and item["verdict_head"] == item["head"]:
        return None if repair_attempted else "review-findings"
    if item["verdict"] == "approve" or "running" in states or not states:
        return None
    return "review"

