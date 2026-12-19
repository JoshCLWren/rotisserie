"""Deterministic completion-action derivation from the factory stage machine.

The action type comes only from trusted factory labels and PR conflict state.
Policy ranking and historical model performance stay primary; this module never
asks a model to infer or authorize an action.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from factory_work_policy import Candidate, build_candidates

MAX_COMPLETION_ACTIONS = 8
ACTIONS_PER_TYPE = 2
COMPLETION_TYPES = ("merge-conflict", "ci-repair", "review-findings", "review")
PRIORITY_NAMES = {0: "unprioritized", 1: "low", 2: "medium", 3: "high", 4: "critical"}


@dataclass(frozen=True)
class CompletionAction:
    """One deterministic, already-eligible PR completion action."""

    action_id: str
    pr: int
    action: str
    stage: str | None
    priority: int
    created_at: str
    head: str
    merge_state: str
    linked_issue: int | None

    def evidence(self) -> dict[str, Any]:
        """Return trusted, normalized fields safe to send to the decision model."""
        return {
            "pr": self.pr,
            "action": self.action,
            "stage": self.stage,
            "priority": PRIORITY_NAMES.get(self.priority, "unprioritized"),
            "age_days": round(action_age_days(self.created_at), 1),
            "merge_state": self.merge_state,
            "linked_issue": self.linked_issue,
            "head": self.head[:12] or "unknown",
        }

    def description(self) -> str:
        """Render one trusted action summary for a choice criterion."""
        return (
            f"PR #{self.pr}: {self.action}; factory stage {self.stage or 'none'}; "
            f"merge state {self.merge_state}; "
            f"priority {PRIORITY_NAMES.get(self.priority, 'unprioritized')}; "
            f"open {action_age_days(self.created_at):.1f} days; "
            f"linked issue #{self.linked_issue if self.linked_issue is not None else 'none'}."
        )


def action_age_days(created_at: str) -> float:
    """Return a bounded age in days from a trusted GitHub timestamp."""
    try:
        created = datetime.fromisoformat(str(created_at).replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError):
        return 0.0
    return max(0.0, (time.time() - created) / 86400)


FAILED_CHECK_STATES = {
    "FAILURE",
    "ERROR",
    "CANCELLED",
    "TIMED_OUT",
    "ACTION_REQUIRED",
    "STARTUP_FAILURE",
    "STALE",
}


def has_failed_check(pr: dict[str, Any]) -> bool:
    """Return whether trusted check metadata proves a failure needs repair.

    ``factory:ci`` can mean CI is still pending. Offering a repair action without
    failing-check evidence would spend a model decision on work the deterministic
    controller refuses to execute.
    """
    rollup = pr.get("statusCheckRollup")
    if not isinstance(rollup, list):
        return False
    for check in rollup:
        if not isinstance(check, dict):
            continue
        conclusion = str(check.get("conclusion") or "").upper()
        state = str(check.get("state") or "").upper()
        if conclusion in FAILED_CHECK_STATES or state in {"FAILURE", "ERROR"}:
            return True
    return False


def _completion_type(candidate: Candidate, pr: dict[str, Any]) -> str | None:
    """Derive the legitimate next operation from existing factory state."""
    if candidate.conflicted:
        return "merge-conflict"
    if candidate.stage == "factory:ci":
        return "ci-repair" if has_failed_check(pr) else None
    if candidate.stage == "factory:changes-requested":
        return "review-findings"
    if candidate.stage == "factory:review":
        return "review"
    return None


def completion_actions(
    issues: list[dict[str, Any]], prs: list[dict[str, Any]]
) -> list[CompletionAction]:
    """Return eligible ordinary-PR completion actions in canonical order.

    The action type is derived from the existing stage machine, never inferred by
    the model. Protected lanes (main-breakage, user-reported) stay out of the
    promotable set so a model cannot displace them; ranking ignores backpressure.
    """
    pr_by_number = {int(pr["number"]): pr for pr in prs if "number" in pr}
    actions: list[CompletionAction] = []
    for candidate in build_candidates(issues, prs, include_backpressured_issues=True):
        if candidate.kind != "pr" or candidate.lane != 3:
            continue
        pr = pr_by_number.get(candidate.number)
        if pr is None:
            continue
        action = _completion_type(candidate, pr)
        if action is None:
            continue
        head = str(pr.get("headRefOid") or "")
        if not head:
            # Provenance for the current commit is required to lease a completion action.
            continue
        actions.append(
            CompletionAction(
                action_id=f"pr-{candidate.number}",
                pr=candidate.number,
                action=action,
                stage=candidate.stage,
                priority=candidate.priority,
                created_at=candidate.created_at,
                head=head,
                merge_state=str(pr.get("mergeStateStatus") or "UNKNOWN").upper(),
                linked_issue=candidate.linked_issue,
            )
        )
    return actions


def select_action_window(actions: list[CompletionAction]) -> list[CompletionAction]:
    """Cover every action class before filling the bounded candidate window."""
    if not actions:
        return []
    grouped: dict[str, list[CompletionAction]] = {}
    for action in actions:
        grouped.setdefault(action.action, []).append(action)
    window: list[CompletionAction] = []
    for action_type in COMPLETION_TYPES:
        window.extend(grouped.get(action_type, [])[:ACTIONS_PER_TYPE])
    if len(window) < min(MAX_COMPLETION_ACTIONS, len(actions)):
        seen = {action.action_id for action in window}
        for action in actions:
            if action.action_id in seen:
                continue
            window.append(action)
            seen.add(action.action_id)
            if len(window) >= MAX_COMPLETION_ACTIONS:
                break
    return window[:MAX_COMPLETION_ACTIONS]
