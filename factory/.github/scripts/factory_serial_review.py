"""Serial CI, source review, merge eligibility helpers (#887).

Split out of factory-review-controller.py, which may only shrink
(file-size ratchet). The controller passes its own callables in so
tests can monkeypatch them on the controller module.

Approval belongs to the PR (#886): once independently approved, a
moved head never reopens source review. Required CI green plus
mechanical merge gates decide eligibility. An unapproved PR whose
head moved waits in the CI stage; review dispatch follows green CI.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable
from typing import Any

import factory_review_history
from factory_formal_post import BoardApprovers, _source_model
from factory_strict_pagination import IncompleteHistory, strict_paged_records


def approved_reconcile(
    pr_number: int,
    head: str,
    *,
    mechanical_merge_gate: Callable[[int, str], dict[str, Any]],
    pr_json: Callable[[int], dict[str, Any]],
    replace_factory_labels: Callable[[int, str, str], Any],
    persist_repair_handoff: Callable[..., Any],
) -> dict[str, Any]:
    """Merge eligibility for an approved PR with green required CI."""
    mechanical = mechanical_merge_gate(pr_number, head)
    current_head = str(pr_json(pr_number).get("headRefOid") or "")
    if current_head != head:
        return {
            "pr": pr_number,
            "status": "retry-ci",
            "head": current_head,
            "reason": "head moved after green CI; approval stands, "
            "recheck current-head CI",
        }
    if mechanical["decision"] == "pass":
        replace_factory_labels(pr_number, "factory:unowned", "factory:ready")
        return {
            "pr": pr_number,
            "status": "ready",
            "head": head,
            "reason": "PR-level approval stands; current-head CI green",
        }
    if mechanical["decision"] == "deny":
        persist_repair_handoff(
            pr_number=pr_number,
            findings=str(mechanical["reason"]),
            reviewer="controller",
            note="Mechanical merge gates failed; approval stands, "
            "repair is mechanical.",
        )
        return {
            "pr": pr_number,
            "status": "changes-requested",
            "head": head,
            "reason": mechanical["reason"],
        }
    return {
        "pr": pr_number,
        "status": "approved-deferred",
        "head": head,
        "reason": mechanical["reason"],
    }


def stale_head(
    *,
    pr_number: int,
    branch: str,
    worker: str,
    excerpt: str,
    current_head: str,
    reviewed_head: str,
    producer: str | None,
    approved: bool,
    return_to_review: Callable[..., dict[str, Any]],
) -> dict[str, Any]:
    """A verdict on a moved head decides nothing about the new head.

    Approved PRs return to the CI stage for mechanical checks only.
    Unapproved PRs also wait in the CI stage: review of the new head
    is dispatched only after required CI passes.
    """
    common = {
        "pr_number": pr_number,
        "branch": branch,
        "worker": worker,
        "reviewer": worker,
        "excerpt": excerpt,
        "head": current_head,
        "receipt_head": reviewed_head,
        "producer": producer,
        "stage": "factory:ci",
    }
    if approved:
        return return_to_review(
            **common,
            verdict="not-ready",
            note=(
                f"Reviewed checkout {reviewed_head} no longer matches "
                f"current head {current_head}. PR-level approval stands; "
                "no fresh source review. Current-head CI and "
                "mergeability are checked mechanically."
            ),
            status="approved-head-moved",
        )
    return return_to_review(
        **common,
        verdict="not-ready",
        note=(
            f"Verdict ignored because the reviewed checkout "
            f"{reviewed_head} no longer matches current head "
            f"{current_head}. Review of the new head waits for green "
            "required CI, then one source review."
        ),
        status="stale-head",
    )



def board_approval(
    outside: Any,
    repo: str,
    pr_number: int,
    head: str,
    fetch: Callable[[str], object],
    authorized: bool,
    approvers: Any,
    gate: Any,
    standing: dict[str, Any] | None,
) -> tuple[bool, Any, Any]:
    """The approval reconcile-ci may act on, given the PR's standing review state.

    A board reviewer posts its verdict as a review on the writer's account
    ("Model: ..." + "Verdict: approve"). The outside-approval reader accepts it
    at this exact head when that model did not write the PR: the same evidence
    the merge authority accepts. Nothing else moves a board-reviewed PR to
    factory:ci, so without this its formal approval is never posted.

    A standing trusted rejection reopens review: no earlier approval, marker or
    review, may answer it. A later independent verdict of the repaired patch
    may survive a subsequent content-preserving rebase.
    """
    if standing is None:
        readable, standing = factory_review_history.review_state_snapshot(repo, pr_number, fetch)
        if not readable:
            return False, approvers, gate  # unreadable history: a rejection may stand
    rejected = bool(standing) and not standing.get("approved")
    if authorized and gate.eligible and not rejected:
        return authorized, approvers, gate
    refused = (False, approvers, gate) if rejected else (authorized, approvers, gate)
    found = outside.authorization(repo, pr_number, head=head, fetch=fetch)
    if found is None:
        return refused
    recovery = None
    if rejected:
        veto = standing or {}
        # An approval of an earlier head never lifts a rejection.
        if found.get("standing") or not _submitted_after(found, veto):
            return refused
        if veto.get("reviewed_sha") == head:
            if not _replaces_dismissal(found, veto, repo, pr_number, head, fetch):
                return refused
            recovery = (repo, pr_number, head, veto["review_id"])
        elif found.get("carried_patch_id") and not _carried_repaired_head(found, veto):
            return refused
    receipt = BoardApprovers(str(found.get("model") or ""), str(found.get("url") or ""), recovery)
    return True, receipt, dataclasses.replace(gate, eligible=True, status="eligible")


def _replaces_dismissal(found, veto, repo, pr, head, fetch) -> bool:
    """Require GitHub's typed owner dismissal of that approval, not a body or a guessed state."""
    if (
        veto.get("native_review_state") != "DISMISSED"
        or found.get("carried_patch_id") or not _source_model(str(found.get("model") or ""))
    ):
        return False
    submission = found["submission"]  # _submitted_after validated its identity and time
    refs = submission.get("head_refs")
    if found.get("head") != head or not isinstance(refs, list) or not any(
        isinstance(ref, str) and 7 <= len(ref) <= 40 and head.lower().startswith(ref.lower())
        for ref in refs
    ):
        return False
    try:
        events = strict_paged_records(fetch, f"issues/{pr}/events")
    except IncompleteHistory:
        return False
    matches = []
    for event in events:
        if event.get("event") != "review_dismissed":
            continue
        target = event.get("dismissed_review")
        if not isinstance(target, dict) or type(target.get("review_id")) is not int:
            return False
        if target["review_id"] == veto["review_id"]:
            matches.append(event)
    if len(matches) != 1:
        return False
    event = matches[0]
    actor, stamp = event.get("actor"), event.get("created_at")
    return (
        type(event.get("id")) is int and event["id"] > 0
        and event.get("performed_via_github_app") is None
        and isinstance(actor, dict) and actor.get("type") == "User"
        and str(actor.get("login") or "").casefold() == repo.split("/")[0].casefold()
        and str(event["dismissed_review"].get("state") or "").upper() == "APPROVED"
        and factory_review_history._valid_review_timestamp(stamp)
        and veto["submitted_at"] <= stamp < submission["at"]
    )


def _submitted_after(found: dict[str, Any], standing: dict[str, Any]) -> bool:
    """Compare validated submission receipts, never fetch approval evidence twice.

    Native review ids break ties within that stream only; a same-second
    conversation comment cannot prove it follows a native rejection.
    """
    submission = found.get("submission")
    if not isinstance(submission, dict):
        return False
    source, stamp, rid = (submission.get(k) for k in ("source", "at", "id"))
    theirs, their_id = standing.get("submitted_at"), standing.get("review_id")
    if (
        source not in ("review", "comment")
        or not factory_review_history._valid_review_timestamp(stamp)
        or not factory_review_history._valid_review_timestamp(theirs)
        or type(rid) is not int or type(their_id) is not int
        or rid <= 0 or their_id <= 0
        or not isinstance(stamp, str) or not isinstance(theirs, str)
    ):
        return False
    if found.get("carried_patch_id"):
        return stamp > theirs
    return stamp > theirs or (source == "review" and stamp == theirs and rid > their_id)


def _carried_repaired_head(found: dict[str, Any], standing: dict[str, Any]) -> bool:
    """A carried approval must name a revision distinct from the rejected one."""
    receipt = found.get("submission")
    refs = receipt.get("head_refs") if isinstance(receipt, dict) else None
    rejected = standing.get("reviewed_sha")
    return bool(
        isinstance(rejected, str) and len(rejected) == 40
        and isinstance(refs, list) and refs
        and all(isinstance(ref, str) and 7 <= len(ref) <= 40
                and all(c in "0123456789abcdef" for c in ref.lower())
                and not rejected.lower().startswith(ref.lower()) for ref in refs)
    )
