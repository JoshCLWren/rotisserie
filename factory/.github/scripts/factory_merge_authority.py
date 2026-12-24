#!/usr/bin/env python3
"""Single merge authority for factory pull requests.

Semantic review, issue acceptance, ownership claims, holds, and mechanical
gates are evaluated together here. Promotion labels, the merge drain, the
canonical merge route and the auto-merge guard consume this decision instead of
re-deriving approval from labels or review markers.

Approval itself is formal and PR-level (issue #886): the latest applicable
trusted formal review decides, and approval survives rebase, main sync,
conflict repair, and CI repair until an explicit later rejection reopens
review. Semantic markers and outside verdicts remain review evidence, but
they never authorize a merge on their own, and no label does. Mechanical
gates stay current-head facts: fresh green required CI, mergeability,
up-to-date base, and exact-head merge fencing at the merge revision, which
is reported separately from the original reviewed SHA.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import SimpleNamespace
from typing import Any


def _decision_head(result: dict[str, Any], head: str) -> dict[str, Any]:
    result["head"] = head
    return result


def _approved_by_author_model(
    controller: Any,
    pr_number: int,
    approval_state: Mapping[str, Any],
    model_comments: Any,
) -> bool:
    """Whether the approval names the model that wrote what it reviewed.

    Judged at the reviewed revision, so a later push never voids an approval.
    An unnamed approving model is assumed distinct. An unreadable reviewed
    commit leaves independence unproven.
    """
    model = str(approval_state.get("model") or "")
    if not model:
        return False
    import factory_approval
    import factory_review_policy as policy

    reviewed = str(approval_state.get("reviewed_sha") or "")
    fetch = getattr(controller, "repo_fetch", None)
    trailers: list[str] = []
    if reviewed and callable(fetch):
        try:
            commit = fetch(f"commits/{reviewed}")
            trailers = factory_approval.commit_trailer_models(
                str(commit["commit"]["message"])
            )
        except Exception:  # noqa: BLE001 - unreadable evidence fails closed
            return True
    _, authors, _ = policy.head_author_record(
        model_comments, pr=pr_number, heads=[reviewed], trailers={reviewed: trailers}
    )
    authors = authors or policy.known_author_models(model_comments, pr=pr_number)
    return any(policy.same_actual_model(model, author) for author in authors)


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
    contributors, provenance_complete = controller.exact_head_provenance(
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
            fetch=getattr(controller, "repo_fetch", None),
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
    # Formal PR-level approval is the only merge-approval signal: labels and
    # semantic markers are evidence, never authorization. Approval belongs
    # to the PR, not the head: a prior reviewed SHA still approves after
    # routine maintenance, and only an explicit later rejection reopens
    # review. Prefer the controller's canonical state reader; derive it
    # from complete review history when the controller exposes a fetch.
    approval_state: dict[str, Any] | None = None
    state_fn = getattr(controller, "pr_level_approval", None)
    if callable(state_fn):
        found = state_fn(pr_number)
        approval_state = dict(found) if isinstance(found, Mapping) else None
    elif callable(getattr(controller, "repo_fetch", None)):
        import factory_approval

        approval_state = factory_approval.formal_pr_approval(
            controller.REPO, pr_number, controller.repo_fetch
        )
    self_approved = bool(
        approval_state
        and approval_state.get("approved")
        and _approved_by_author_model(controller, pr_number, approval_state, model_comments)
    )
    if self_approved:
        approval_state = {**approval_state, "status": "not_independent", "approved": False}
    if approval_state is not None:
        formal = bool(approval_state.get("approved"))
    else:
        formal_fn = getattr(controller, "formal_head_approval", None)
        formal = bool(formal_fn(pr_number, head)) if callable(formal_fn) else False
    result["formal_approval"] = formal
    if approval_state is not None:
        # Receipts distinguish the reviewed revision from the merge revision.
        result["approval_state"] = {**approval_state, "merge_sha": head}
    if not formal:
        rejected = bool(approval_state) and not approval_state.get("approved")
        result.update(
            {
                "decision": "deny",
                "reason": (
                    "the approving model authored the reviewed revision"
                    if self_approved
                    else "latest formal review rejected this PR; review is reopened"
                    if rejected
                    else "no formal reviewer APPROVED review for this PR "
                    "(labels and semantic markers never grant approval)"
                ),
                "_early": "unauthorized",
            }
        )
        return result
    if approval_state is None and not semantic and not outside_approval:
        # A bare formal-approval boolean (no derived PR-level state from
        # complete history) does not waive the semantic/outside evidence
        # gate. A derived approved state does: it is the durable verdict.
        result.update(
            {
                "decision": "deny",
                "reason": getattr(review_gate, "reason", "")
                or "no authorized approval evidence",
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
