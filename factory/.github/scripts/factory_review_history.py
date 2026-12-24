#!/usr/bin/env python3
"""Read complete formal review history from GitHub and derive approval.

Malformed, truncated, or duplicate-identity history fails closed: approval
is never derived from partial evidence. Deciding what the history means is
``factory_approval_policy``; this module only reads and validates.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from datetime import datetime

from factory_approval_evidence import _gh
from factory_approval_policy import _READ_ERRORS, pr_level_review_state
from factory_strict_pagination import strict_paged_records


def formal_approved_at_head(
    repo: str, pr: int, head: str, *, reviewer: str | None = None, gh=_gh
) -> bool:
    """True when the PR-level formal review state is approved.

    ``head`` is retained for caller compatibility; approval belongs to the
    PR, not the head, so a prior reviewed SHA still approves after routine
    maintenance moved the head.
    """
    try:
        out = gh(
            [
                "api",
                "--paginate",
                f"repos/{repo}/pulls/{pr}/reviews?per_page=100",
                "--jq",
                ".[] | {id, login: .user.login, state, commit_id, submitted_at, body, author_association}",
            ]
        )
        reviews = [
            {
                "user": {"login": row.get("login")},
                "state": row.get("state"),
                "commit_id": row.get("commit_id"),
                "submitted_at": row.get("submitted_at"),
                "id": row.get("id"),
                "body": row.get("body"),
                "author_association": row.get("author_association"),
            }
            for line in out.splitlines()
            if line.strip()
            for row in [json.loads(line)]
            if isinstance(row, dict)
        ]
        author = gh(
            ["api", f"repos/{repo}/pulls/{pr}", "--jq", ".user.login"]
        ).strip()
    except _READ_ERRORS:
        return False
    state = pr_level_review_state(
        reviews, reviewer=reviewer, author_login=author or None
    )
    return bool(state and state["approved"])


def _valid_review_timestamp(stamp: object) -> bool:
    """GitHub's canonical second-resolution UTC timestamp, with a valid calendar date."""
    if not isinstance(stamp, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", stamp
    ):
        return False
    try:
        datetime.fromisoformat(stamp)
    except ValueError:
        return False
    return True


def _strict_review_history(pr: int, fetch) -> tuple[list[dict], str] | None:
    """Complete validated review history plus PR author, or None.

    Malformed, truncated, or duplicate-identity history fails closed:
    approval is never derived from partial evidence.
    """
    try:
        rows = strict_paged_records(fetch, f"pulls/{pr}/reviews")
        seen: set[int] = set()
        for row in rows:
            review_id = row.get("id")
            user = row.get("user")
            login = user.get("login") if isinstance(user, dict) else None
            state = row.get("state")
            commit = row.get("commit_id")
            stamp = row.get("submitted_at")
            if (
                type(review_id) is not int or review_id <= 0 or review_id in seen
                or not isinstance(login, str) or not login.strip()
                or not isinstance(state, str)
                or state not in {
                    "APPROVED", "CHANGES_REQUESTED", "COMMENTED", "DISMISSED", "PENDING"
                }
                or not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit)
                or (
                    not (state == "PENDING" and stamp is None)
                    and not _valid_review_timestamp(stamp)
                )
            ):
                return None
            seen.add(review_id)
        pull = fetch(f"pulls/{pr}")
        author = str(((pull or {}).get("user") or {}).get("login") or "")
    except Exception:  # noqa: BLE001 - unreadable reviews never approve
        return None
    return rows, author


def formal_pr_approval(
    repo: str,
    pr: int,
    fetch,
    *,
    contributor_models: Sequence[str] = (),
) -> dict[str, object] | None:
    """Canonical PR-level review state via a REST ``fetch(path)`` reader.

    This is the state #887's controller/dispatch integration consumes.
    Returns None when history is incomplete or independence is unproven;
    a returned state with ``approved`` False is an explicit later rejection.
    """
    history = _strict_review_history(pr, fetch)
    if history is None:
        return None
    rows, author = history
    return pr_level_review_state(
        rows, author_login=author or None, contributor_models=contributor_models
    )


def formal_head_approval(repo: str, pr: int, head: str, fetch) -> bool:
    """PR-level formal approval via a REST reader; fails closed.

    ``head`` is retained for caller compatibility and recorded by callers
    as the merge revision; it does not need to equal the reviewed SHA.
    """
    state = formal_pr_approval(repo, pr, fetch)
    return bool(state and state["approved"])


def strip_stale_approved(repo: str, rows: list[dict], gh=_gh) -> dict[str, object]:
    """Remove ``factory:approved`` where no formal approval backs it.

    ``rows`` are open-PR dicts (number/head_sha/labels/head_ref). The label
    is legacy visibility only; when the PR-level formal review state is not
    approved it is stripped so the false signal dies. Approval on a prior
    reviewed SHA keeps it: routine maintenance does not clear approval.
    """
    stripped: list[dict[str, object]] = []
    kept: list[dict[str, object]] = []
    errors: list[dict[str, object]] = []
    for row in rows:
        labels = [str(x) for x in row.get("labels") or []]
        if "factory:approved" not in labels:
            continue
        is_factory = (
            "factory" in labels
            or any(name.startswith("factory:") for name in labels)
            or str(row.get("head_ref") or "").startswith("factory/")
        )
        if not is_factory:
            continue
        number, head = int(str(row.get("number"))), str(row.get("head_sha") or "")
        if not head:
            errors.append({"pr": number, "error": "pull request has no head SHA"})
            continue
        if formal_approved_at_head(repo, number, head, gh=gh):
            kept.append({"pr": number, "head": head})
            continue
        try:
            gh(["api", "--method", "DELETE",
                f"repos/{repo}/issues/{number}/labels/factory:approved", "--silent"])
            stripped.append({"pr": number, "head": head})
        except RuntimeError as exc:
            errors.append({"pr": number, "error": str(exc)})
    return {"stripped": stripped, "kept": kept, "errors": errors}
