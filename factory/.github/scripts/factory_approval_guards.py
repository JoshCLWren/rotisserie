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
    import factory_approval

    if not re.fullmatch(r"[0-9a-f]{40}", head or ""):
        return False

    def _fetch(path: str) -> object:
        return gh_json(["api", f"repos/{repo}/{path.lstrip('/')}"])

    try:
        approved = factory_approval.formal_head_approval(repo, pr_number, head, _fetch)
    except Exception:
        return False
    if not approved:
        return False
    try:
        pages = gh_json(["api", "--paginate", "--slurp", f"repos/{repo}/pulls/{pr_number}/reviews?per_page=100"])
    except RuntimeError:
        return False
    rows: list[dict[str, object]] = []
    if isinstance(pages, list):
        for page in pages:
            if isinstance(page, list):
                rows.extend(item for item in page if isinstance(item, dict))
            elif isinstance(page, dict):
                rows.append(page)
    for review in rows:
        user = review.get("user")
        author = str((user or {}).get("login") or "") if isinstance(user, dict) else ""
        if author in {"coderabbitai", "coderabbitai[bot]"}:
            continue
        if str(review.get("state") or "") == "CHANGES_REQUESTED" and str(review.get("commit_id") or "") == head:
            return False
    return True
