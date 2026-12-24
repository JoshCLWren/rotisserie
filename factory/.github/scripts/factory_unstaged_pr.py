"""Conservative review-stage repair for otherwise unheld, stage-less PRs."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import factory_claim_label_write as claim_labels
import factory_state_ledger as ledger
import factory_turso_stage
from factory_issue_intake_guard import sliced_issue
from factory_issue_pr_guard import whole_issue_claims
from factory_merge_guard import HOLD_LABELS
from factory_work_policy import (
    BLOCKED_LABELS,
    STAGE_LABELS,
    agent_hold,
    is_manual_only,
    linked_issue_from_pr,
    owner_of,
)

_HOLDS = (
    BLOCKED_LABELS
    | HOLD_LABELS
    | {
        "factory:claimed",
        "factory:override",
        "factory:cooling",
        "factory:duplicate",
        "factory:gate-rejected",
        "factory:needs-split",
        "factory:approved",
        "ralph-status:done",
    }
)


def inventory_labels(item: Any) -> set[str] | None:
    if not isinstance(item, dict) or type(item.get("number")) is not int or item["number"] < 1:
        return None
    return claim_labels.exact_label_names(item, item["number"])


def _known_body(item: dict[str, Any]) -> bool:
    return "body" in item and (item["body"] is None or isinstance(item["body"], str))


def _unheld(item: dict[str, Any], labels: set[str]) -> bool:
    return (
        _known_body(item)
        and owner_of(labels) in (None, "factory:unowned")
        and not (labels & _HOLDS)
        and not agent_hold(labels)
        and not is_manual_only(item["body"])
    )


def eligible(item: dict[str, Any]) -> bool:
    """An open-inventory PR must have explicit non-draft and complete label evidence."""
    labels = inventory_labels(item)
    return (
        labels is not None
        and str(item.get("state", "OPEN")).upper() == "OPEN"
        and item.get("isDraft", item.get("draft")) is False
        and "factory" in labels
        and not (labels & STAGE_LABELS)
        and _unheld(item, labels)
    )


def _known_head(pr: dict[str, Any]) -> bool:
    head = pr.get("head")
    return isinstance(head, dict) and isinstance(head.get("ref"), str) and bool(head["ref"].strip())


def _linked(pr: dict[str, Any]) -> int | None:
    shaped = {**pr, "headRefName": (pr.get("head") or {}).get("ref")}
    return whole_issue_claims(shaped) or linked_issue_from_pr(shaped) or sliced_issue(shaped)


def _open_target(item: Any, number: int) -> set[str] | None:
    labels = claim_labels.exact_label_names(item, number)
    if labels is None or item.get("state") != "open" or not _known_body(item):
        return None
    return labels


@dataclass
class Repair:
    """Existing controller-operation leases fence a one-shot projection."""

    repo: str
    number: int
    linked: int | None
    read_target: Callable[[int], dict[str, Any]]
    read_pr: Callable[[int], dict[str, Any]]
    timeout: int
    tokens: dict[int, str] = field(default_factory=dict)
    unresolved: bool = False

    def linked_unheld(self) -> bool:
        if self.linked is None:
            return True
        item = self.read_target(self.linked)
        labels = _open_target(item, self.linked)
        return labels is not None and "pull_request" not in item and _unheld(item, labels)

    def owns(self, remaining: int = 0) -> bool:
        for number, token in self.tokens.items():
            row = ledger.target_lease(self.repo, number)
            if not row or row.get("claim_id") != token:
                return False
            try:
                expires = datetime.fromisoformat(row["expires_at"])
                if (expires - datetime.now(UTC)).total_seconds() <= remaining:
                    return False
            except TypeError, ValueError, KeyError:
                return False
        return bool(self.tokens)

    def _same_pr(self, target: dict[str, Any], pr: dict[str, Any], expected: set[str]) -> bool:
        return (
            _open_target(target, self.number) == expected
            and "pull_request" in target
            and _open_target(pr, self.number) == expected
            and pr.get("draft") is False
            and target["body"] == pr["body"]
            and _known_head(pr)
            and _linked(pr) == self.linked
        )

    def eligible(self, target: dict[str, Any]) -> bool:
        labels = _open_target(target, self.number)
        if labels is None:
            return False
        pr = self.read_pr(self.number)
        if not self._same_pr(target, pr, labels) or not eligible(pr) or not self.linked_unheld():
            return False
        # The operation leases themselves are expected; every other live claim
        # and any authoritative stage remain a reason to leave the PR alone.
        for row in ledger.list_leases(self.repo):
            if (
                row.get("active")
                and row.get("claim_id") not in self.tokens.values()
                and set(row.get("targets") or ()) & self.tokens.keys()
            ):
                return False
        held, stages = factory_turso_stage.read_projection_facts(self.repo)
        if any(
            row.get("active") and row.get("claim_id") != token
            for number, token in self.tokens.items()
            for row in held.get(number, [])
        ):
            return False
        record = stages.get(self.number)
        return (record is None or record == (None, "inferred")) and self.owns(self.timeout + 15)

    def put(
        self, target: dict[str, Any], labels: list[str], send: Callable[[], str]
    ) -> dict[str, Any] | None:
        """Even a successful PUT needs exact live confirmation before discovery refresh."""
        # Re-read visible state after the store checks, immediately before sending.
        before = self.read_target(self.number)
        pr = self.read_pr(self.number)
        previous = _open_target(target, self.number)
        if (
            previous is None
            or not self._same_pr(before, pr, previous)
            or before["body"] != target["body"]
            or not eligible(pr)
            or not self.linked_unheld()
            or not self.owns(self.timeout + 15)
        ):
            return None
        self.unresolved = True
        try:
            claim_labels.project_once(self.repo, self.number, labels, send)
        except claim_labels.UncertainClaimPut:
            # Never retry the stale full label set. Confirm the exact state or
            # keep the operation lease until its bounded expiry.
            pass
        observed = self.read_target(self.number)
        pr = self.read_pr(self.number)
        if (
            not self._same_pr(observed, pr, set(labels))
            or not _unheld(pr, set(labels))
            or not self.linked_unheld()
            or not self.owns()
        ):
            return None
        self.unresolved = False
        return observed


def repair(
    repo: str,
    number: int,
    read_target: Callable[[int], dict[str, Any]],
    read_pr: Callable[[int], dict[str, Any]],
    replace: Callable[..., bool],
    timeout: int,
) -> bool:
    """No safe fence means no new normalization; ordinary legacy repairs remain unchanged."""
    if not ledger.enabled() or timeout + 15 >= 3600:
        return False
    pr = read_pr(number)
    if _open_target(pr, number) is None or not _known_head(pr) or not eligible(pr):
        return False
    guard = Repair(repo, number, _linked(pr), read_target, read_pr, timeout)
    if guard.linked == number or not guard.linked_unheld():
        return False
    targets = {number} if guard.linked is None else {number, guard.linked}
    ttl = min(3600, max(300, timeout * 2 + 60))
    try:
        for target in sorted(targets):
            token = ledger.acquire_operation_lease(repo, "unstaged-pr-review", target, ttl)
            if not token:
                return False
            guard.tokens[target] = token
        return replace(number, "factory:unowned", "factory:review", unstaged_pr=guard)
    finally:
        if not guard.unresolved:
            for target, token in guard.tokens.items():
                ledger.release_operation_lease(
                    repo, target, token, "unstaged PR review projection finished"
                )
