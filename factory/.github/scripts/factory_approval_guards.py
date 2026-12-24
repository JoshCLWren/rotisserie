#!/usr/bin/env python3
"""Guards for 7448: do not displace a formal APPROVE with no blocking findings."""
from __future__ import annotations

import re
from typing import Any, Callable


def approve_deny_should_preserve(
    pr_number: int,
    head: str,
    formal_head_approval_fn: Callable[..., bool],
    current_head_review_gate_fn: Callable[..., dict[str, Any]],
) -> bool:
    """Approve+delivery-deny: keep owner/labels when formal APPROVE has no findings."""
    try:
        approved = bool(formal_head_approval_fn(pr_number, head))
        blockers = current_head_review_gate_fn(pr_number, head)
    except (RuntimeError, ValueError):
        return False
    return approved and isinstance(blockers, dict) and blockers.get("decision") == "pass"


def head_has_formal_approval_no_findings(repo: str, pr_number: int, head: str, gh_json: Callable[..., object]) -> bool:
    """Exact-head formal APPROVE exists and no current-head CHANGES_REQUESTED."""
    return dispatch_review_hold(repo, pr_number, head, gh_json, reviewing=False) != ""


def _needs_repair(repo, pr_number, gh_json) -> bool:
    """Live PR state says there is red CI, findings, or a conflict to repair."""
    try:
        pull = gh_json(["api", f"repos/{repo}/pulls/{pr_number}"])
        labels = {label.get("name") for label in pull.get("labels") or []}
        state = str(pull.get("mergeable_state") or "").lower()
        conflicted = pull.get("mergeable") is False or state == "dirty"
    except (RuntimeError, AttributeError, TypeError):
        return False
    return conflicted or bool(labels & {"factory:ci", "factory:changes-requested"})


def dispatch_review_hold(
    repo: str, pr_number: int, head: str, gh_json: Callable[..., object], *, reviewing: bool,
    trusted_review: Callable[[dict[str, object]], bool] | None = None,
) -> str:
    """Positive current-head evidence that prevents a redundant dispatch.

    Approval holds every claim except repair of red CI, findings or a conflict. Changes hold only another
    review while the visibility controller projects the repair stage.
    """
    import factory_approval

    if not re.fullmatch(r"[0-9a-f]{40}", head or ""):
        return ""

    def _fetch(path: str) -> object:
        return gh_json(["api", f"repos/{repo}/{path.lstrip('/')}"])

    try:
        approved = factory_approval.formal_head_approval(repo, pr_number, head, _fetch)
    except Exception:
        approved = False
    if not approved and not reviewing:
        return ""
    if approved and not reviewing and _needs_repair(repo, pr_number, gh_json):
        return ""  # approval survives pushes; repair work still gets through
    try:
        pages = gh_json(["api", "--paginate", "--slurp", f"repos/{repo}/pulls/{pr_number}/reviews?per_page=100"])
    except RuntimeError:
        return ""
    rows: list[dict[str, object]] = []
    if isinstance(pages, list):
        for page in pages:
            if isinstance(page, list):
                rows.extend(item for item in page if isinstance(item, dict))
            elif isinstance(page, dict):
                rows.append(page)
    has_findings = False
    for review in rows:
        user = review.get("user")
        author = str((user or {}).get("login") or "") if isinstance(user, dict) else ""
        if author in {"coderabbitai", "coderabbitai[bot]"}:
            continue
        if str(review.get("state") or "") == "CHANGES_REQUESTED" and str(review.get("commit_id") or "") == head:
            has_findings = True
            # Only evidence that can route the PR through the existing trusted
            # visibility transition stops another review. Untrusted App finds
            # cannot strand a PR in the review lane.
            if reviewing and trusted_review is not None and trusted_review(review):
                return "current head has CHANGES_REQUESTED; waiting for repair-stage projection"
    return "formal APPROVE with no findings" if approved and not has_findings else ""
