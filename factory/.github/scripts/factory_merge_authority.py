#!/usr/bin/env python3
"""Single current-commit merge authority for factory pull requests.

Semantic review, issue acceptance, ownership claims, holds, and mechanical
gates are evaluated together here. Promotion labels, the merge drain, the
canonical merge route and the auto-merge guard consume this decision instead of
re-deriving approval from labels or review markers.

Approval itself is formal only: the designated formal reviewer's APPROVED
review on the current commit is required. Semantic markers and outside verdicts
remain review evidence (and can waive acceptance via the outside-approval
reader), but they never authorize a merge on their own, and no label does.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import SimpleNamespace
from typing import Any


def _decision_head(result: dict[str, Any], head: str) -> dict[str, Any]:
    result["head"] = head
    return result


def evaluate(
    controller: Any,
    pr_number: int,
    expected_head: str | None = None,
    *,
    require_ready: bool = True,
    skip_checks: bool = False,
) -> dict[str, Any]:
    """Return one fail-closed authorization decision for an exact PR head."""
    if isinstance(controller, Mapping):
        controller = SimpleNamespace(**controller)
    pr = controller.pr_json(pr_number)
    head = str(pr.get("headRefOid") or "")
    labels = controller.labels_of(pr)
    held = controller.factory_merge_guard.hold_labels(labels)
    if held:
        return _decision_head(
            {
                "authorized": False,
                "decision": "deny",
                "reason": "hold labels present: " + ", ".join(held),
                "_early": "hold",
            },
            head,
        )
    if str(pr.get("state")) != "OPEN":
        return _decision_head(
            {
                "authorized": False,
                "decision": "deny",
                "reason": "pull request is not open",
                "_early": "deny",
            },
            head,
        )
    if bool(pr.get("isDraft")):
        return _decision_head(
            {
                "authorized": False,
                "decision": "deny",
                "reason": "pull request is a draft",
                "_early": "deny",
            },
            head,
        )
    if expected_head is not None and head != expected_head:
        return _decision_head(
            {
                "authorized": False,
                "decision": "deny",
                "reason": "pull request head changed after authorization",
                "_early": "deny",
            },
            head,
        )
    if not controller.HEAD_RE.fullmatch(head):
        return _decision_head(
            {
                "authorized": False,
                "decision": "deny",
                "reason": "current head is missing or invalid",
                "_early": "deny",
            },
            head,
        )
    if require_ready and "factory:ready" not in labels:
        return _decision_head(
            {
                "authorized": False,
                "decision": "deny",
                "reason": "factory:ready is not present",
                "_early": "deny",
            },
            head,
        )
    outside = controller.outside_claim(pr_number, pr)
    if outside is not None:
        return _decision_head(
            {
                "authorized": False,
                "decision": "retry",
                "reason": outside,
                "outside_claim": True,
                "_early": "claim",
            },
            head,
        )

    branch = str(pr.get("headRefName") or "")
    body = str(pr.get("body") or "")
    producer = controller.producer_worker_from_pr(branch=branch, body=body)
    comments = controller.review_comment_bodies(pr_number)
    model_comments = controller.model_comment_bodies(pr_number)
    approvers, strict_comments = controller._carry.approval(
        comments, pr=pr_number, head=head, repo=controller.REPO
    )
    contributors, provenance_complete = controller.provenance_for_head(
        reviewer_comments=strict_comments if strict_comments is not None else comments,
        model_comments=model_comments,
        pr_number=pr_number,
        head=head,
        producer=producer,
    )
    review_gate = controller.review_eligibility(
        pr_number, head, approvers=approvers, model_comments=model_comments
    )
    cross_model = bool(review_gate.eligible)
    semantic = cross_model and bool(
        controller.head_has_authorized_approval(
            contributors=contributors,
            approvers=approvers,
            provenance_complete=provenance_complete,
            model_cleared=review_gate.cleared_agents,
        )
    )
    outside_approval = None
    if not semantic:
        outside_approval = controller._outside_approval.authorization(
            controller.REPO,
            pr_number,
            head=head,
            fetch=controller.repo_fetch,
        )
    result: dict[str, Any] = {
        "authorized": False,
        "head": head,
        "producer": producer,
        "contributors": sorted(contributors),
        "provenance_complete": provenance_complete,
        "approvers": sorted(approvers),
        "cross_model_review": cross_model,
    }
    # Formal approval is the only merge-approval signal: labels and semantic
    # markers are evidence, never authorization. The designated formal
    # reviewer's APPROVED review on this current commit (reviewer != PR author,
    # enforced by the controller reader) must be present before any merge.
    formal_fn = getattr(controller, "formal_head_approval", None)
    formal = bool(formal_fn(pr_number, head)) if callable(formal_fn) else False
    result["formal_approval"] = formal
    if not formal:
        result.update(
            {
                "decision": "deny",
                "reason": (
                    "no formal reviewer APPROVED review on the current commit "
                    "(labels and semantic markers never grant approval)"
                ),
                "_early": "unauthorized",
            }
        )
        return result
    if not semantic and not outside_approval:
        result.update(
            {
                "decision": "deny",
                "reason": getattr(review_gate, "reason", "")
                or "no authorized approval on the current commit",
                "_early": "unauthorized",
            }
        )
        return result
    mechanical = controller.mechanical_merge_gate(
        pr_number, head, skip_checks=skip_checks
    )
    result.update(
        {
            "decision": mechanical["decision"],
            "reason": mechanical["reason"],
            "mechanical": mechanical,
        }
    )
    if outside_approval is not None:
        result["outside_approval"] = outside_approval
    if mechanical["decision"] == "pass":
        result["authorized"] = True
    return result


def demote_stage(reason: str) -> str:
    """Repair for conflicts/red checks; review for stale approval or acceptance."""
    text = reason.lower()
    return ("factory:changes-requested" if "merge conflict" in text
            or "checks failed" in text or "required checks failed" in text
            else "factory:review")


def without_internal(result: Mapping[str, Any]) -> dict[str, Any]:
    """Copy a decision without the controller-private routing marker."""
    return {key: value for key, value in result.items() if key != "_early"}
