"""Conservative review-stage repair for otherwise unheld, stage-less PRs."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import factory_state_ledger as ledger
import factory_turso_stage
from factory_merge_guard import HOLD_LABELS
from factory_work_policy import (
    BLOCKED_LABELS,
    STAGE_LABELS,
    agent_hold,
    is_manual_only,
    labels_of,
    linked_issue_from_pr,
    owner_of,
)

# These other state projections must not be mistaken for an unclassified PR.
_HOLDS = (
    BLOCKED_LABELS
    | HOLD_LABELS
    | {
        "factory:claimed",
        "factory:cooling",
        "factory:duplicate",
        "factory:gate-rejected",
        "factory:needs-split",
        "factory:approved",
        "ralph-status:done",
    }
)


def eligible(item: dict[str, Any]) -> bool:
    """Check an open-PR inventory row; explicit draft evidence is required."""
    labels = labels_of(item)
    return (
        str(item.get("state", "OPEN")).upper() == "OPEN"
        and item.get("isDraft", item.get("draft")) is False
        and "body" in item
        and (item["body"] is None or isinstance(item["body"], str))
        and "factory" in labels
        and owner_of(labels) in (None, "factory:unowned")
        and not (labels & (STAGE_LABELS | _HOLDS))
        and not agent_hold(labels)
        and not is_manual_only(item["body"])
    )


def live_eligible(
    repo: str,
    number: int,
    target: dict[str, Any],
    read_pr: Callable[[int], dict[str, Any]],
) -> bool:
    """Recheck both live payloads and store facts immediately before a label PUT."""
    if target.get("state") != "open" or "pull_request" not in target:
        return False
    pr = read_pr(number)
    if pr.get("state") != "open" or not eligible(pr):
        return False
    if labels_of(pr) != labels_of(target) or is_manual_only(target.get("body")):
        return False
    if not ledger.enabled():
        return not ledger.required()

    # A label-only orphan is not enough evidence to override recorded state.
    # A failed store read propagates, rather than treating unknown as unowned.
    linked = linked_issue_from_pr(
        {
            **pr,
            "headRefName": (pr.get("head") or {}).get("ref"),
        }
    )
    relevant = {number} if linked is None else {number, linked}
    if relevant & ledger.leased_issue_numbers(repo):
        return False
    held, stages = factory_turso_stage.read_projection_facts(repo)
    if any(row.get("active") for n in relevant for row in held.get(n, [])):
        return False
    record = stages.get(number)
    return record is None or record == (None, "inferred")
