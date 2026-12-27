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
from typing import Any

from factory_approval_evidence import _gh
from factory_approval_policy import _READ_ERRORS, pr_level_review_state
from factory_strict_pagination import strict_paged_records
import factory_re_age_provenance as re_age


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
                ".[] | {id, login: .user.login, state, commit_id, submitted_at, "
                "body, author_association}",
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
        reviews, reviewer=reviewer, author_login=author or None, repo=repo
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


def _strict_review_history(pr: int, fetch) -> tuple[list[dict], str, dict] | None:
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
        if not isinstance(pull, dict):
            return None
        author = str(((pull or {}).get("user") or {}).get("login") or "")
    except Exception:  # noqa: BLE001 - unreadable reviews never approve
        return None
    return rows, author, pull


def review_state_snapshot(repo: str, pr: int, fetch) -> tuple[bool, dict[str, object] | None]:
    """(readable, PR-level review state) from one read of the review history.

    ``formal_pr_approval`` returns None both when no review decides and when
    history is unreadable; callers that must fail closed take both answers
    from the same snapshot so a rejection in it is never discarded.
    """
    history = _strict_review_history(pr, fetch)
    if history is None:
        return False, None
    rows, author, pull = history
    try:
        state = pr_level_review_state(rows, author_login=author or None, repo=repo)
        return True, re_age.formal_state(fetch, pr, pull, state, rows)
    except _READ_ERRORS:
        return False, None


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
    rows, author, pull = history
    try:
        state = pr_level_review_state(
            rows, author_login=author or None, contributor_models=contributor_models, repo=repo
        )
        return re_age.formal_state(fetch, pr, pull, state, rows)
    except _READ_ERRORS:
        return None


def _source_comments(pr: int, rows: list[dict[str, Any]], owner: str) -> list[dict]:
    """Read authenticated review receipts; a marker quoted in prose is not a receipt."""
    import factory_outside_verdict as verdicts
    import factory_review_policy as semantic

    seen: set[int] = set()
    decisions: list[dict] = []
    trusted: list[tuple[str, int, str]] = []
    for row in rows:
        rid, stamp, body = row.get("id"), row.get("created_at"), row.get("body")
        user = row.get("user")
        if (
            type(rid) is not int
            or rid <= 0
            or rid in seen
            or not isinstance(stamp, str)
            or not _valid_review_timestamp(stamp)
            or not isinstance(body, str)
            or not isinstance(user, dict)
            or not isinstance(user.get("login"), str)
            or not user["login"].strip()
        ):
            raise ValueError("incomplete PR comment history")
        seen.add(rid)
        if semantic.controller_comment_bodies([row]):
            if row.get("updated_at") != stamp and body.startswith(
                (
                    "<!-- " + semantic.MARKER_PREFIX + "-factory-semantic-",
                    "<!-- " + semantic.MARKER_PREFIX + "-agent-model-",
                )
            ):
                raise ValueError("edited controller receipt requires reconciliation")
            trusted.append((stamp, rid, body))
        elif (
            verdicts.owner_authored(row, owner) and verdicts.verdict_of(body) == "changes-requested"
        ):
            # An outside approval is accepted through its controller-imported
            # receipt, never by treating free-form owner prose as a native review.
            if not semantic.performed_via_untrusted_app(row):
                decisions.append(
                    {
                        "approved": False,
                        "submitted_at": stamp,
                        "review_id": rid,
                        "source": "outside_comment",
                        "reviewer": user["login"],
                        "reviewed_sha": None,
                    }
                )
    trusted.sort()
    bodies = [body for _, _, body in trusted]
    authors = semantic.known_author_models(bodies, pr=pr)
    contributors = semantic.recorded_pr_contributors(bodies, pr=pr)
    for stamp, rid, body in trusted:
        marker = semantic.parse_review_marker(body.partition("\n")[0])
        if not marker or int(marker["pr"]) != pr:
            continue
        verdict, head, reviewer = marker["verdict"], marker["head"], marker["reviewer"]
        model = None
        legacy_model_record = False
        if verdict == "approve":
            # The external bridge writes its validated approval before its
            # reviewer-model marker. Bind those records by PR, revision AND
            # actual reviewer; never borrow a different worker's attestation.
            models = {
                m
                for m, a in semantic.head_reviewer_models(bodies, pr=pr, head=head)
                if a == semantic.marker_model_token(reviewer)
            }
            # Missing model metadata is unknown, not proof of self-review.
            # Conflicting attestations cannot identify an original model.
            if len(models) > 1:
                continue
            model = next(iter(models), None)
            if model is not None:
                legacy_model_record = any(
                    (record := semantic.parse_agent_model_review_marker(candidate)) is not None
                    and int(record["pr"]) == pr and record["head"] == head
                    and semantic.marker_model_token(record["reviewer_agent"]) == semantic.marker_model_token(reviewer)
                    and record["reviewer"] == model
                    for candidate in bodies
                )
            if model is not None and any(semantic.same_actual_model(model, a) for a in authors):
                continue
            if model is None and (reviewer == marker["producer"] or reviewer in contributors):
                continue
        elif verdict not in {
            "repair",
            "reject",
            "duplicate",
            "delivered",
            "superseded",
            "obsolete",
        }:
            continue
        decisions.append(
            {
                "approved": verdict == "approve",
                "reviewed_sha": head,
                "review_id": rid,
                "reviewer": reviewer,
                "submitted_at": stamp,
                "model": model,
                "provider": None,
                "source": "controller_comment",
                **({"legacy_model_record": True} if legacy_model_record else {}),
            }
        )
    return decisions


def pr_source_review_state(repo: str, pr: int, fetch) -> dict[str, Any] | None:
    """Scheduling evidence only. Never use a semantic verdict as native merge authorization.

    Preserve the original reviewed revision even through changed-patch
    maintenance. Read complete native reviews and comments so a later veto
    cannot be hidden. If distinct streams have the same second, veto wins.
    """
    history = _strict_review_history(pr, fetch)
    if history is None:
        return None
    reviews, author, pull = history
    if not author.strip() or author.lower() == "null":
        return None
    try:
        comments = strict_paged_records(fetch, f"issues/{pr}/comments")
        decisions = _source_comments(pr, comments, repo.split("/", 1)[0])
        authors = re_age.predecessor_evidence(fetch, pr, pull)
    except _READ_ERRORS:
        return None
    decisions = [
        d for d in decisions if not (d["approved"] and re_age.known_historical_pair(d, authors))
    ]
    formal = pr_level_review_state(reviews, author_login=author, repo=repo)
    formal = re_age.formal_state(fetch, pr, pull, formal, reviews, comments, authors)
    if formal:
        decisions.append({**formal, "source": "native_review"})
    # GitHub retains the original submitted_at when a review is dismissed.
    # A mirrored source marker on that same revision cannot override a
    # dismissal whose transition time the reviews API does not supply.
    dismissed = {
        r["commit_id"]
        for r in reviews
        if r["state"] == "DISMISSED"
        and (
            r.get("author_association") in ("OWNER", "MEMBER", "COLLABORATOR")
            or formal
            and r["user"]["login"].lower() == formal["reviewer"]
        )
    }
    decisions = [
        d
        for d in decisions
        if not (
            d["source"] == "controller_comment" and d["approved"] and d["reviewed_sha"] in dismissed
        )
    ]
    if not decisions:
        return None
    return max(decisions, key=lambda d: (d["submitted_at"], not d["approved"], d["review_id"]))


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
