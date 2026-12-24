#!/usr/bin/env python3
"""Reviewer independence evidence for merge authorization.

Reads the reviewed revision's producer model and compares it with the
approving model. Deciding merge authorization from that evidence is
``factory_merge_authority``; this module only answers the independence
question and fails closed on unreadable evidence.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


def approved_by_author_model(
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
