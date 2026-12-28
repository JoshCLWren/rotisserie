"""Why a change request stands against a pull request, read from outside evidence."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

import factory_outside_verdict as verdicts
import factory_review_policy as policy

LEGACY_REPAIR = re.compile(r"-factory-review-v\d+:(?P<head>[0-9a-f]{40}):changes-required -->")
UNTRUSTED_REVIEWERS = frozenset({"coderabbitai", "coderabbitai[bot]"})


def change_request(
    reviews: Iterable[Mapping[str, Any]],
    comments: Iterable[Mapping[str, Any]],
    *,
    head: str,
    owner: str,
    pr: int | None = None,
) -> str:
    """Why a change request stands on head, or across this PR when head is empty."""
    comments = list(comments)
    target = "this head" if head else "this PR"
    for review in reviews:
        login = str((review.get("user") or {}).get("login") or "")
        if (head and review.get("commit_id") != head) or login in UNTRUSTED_REVIEWERS:
            continue
        # The PR-level native reader has already considered authoritative
        # review states; do not promote an unrelated outsider to a PR veto.
        if not head and not (
            verdicts.owner_authored(review, owner)
            or review.get("author_association") in policy.TRUSTED_COMMENT_ASSOCIATIONS
        ):
            continue
        if str(review.get("state") or "").upper() == "CHANGES_REQUESTED":
            return f"{login} requested changes on {target}"
        if (
            verdicts.owner_authored(review, owner)
            and verdicts.verdict_of(str(review.get("body") or "")) == "changes-requested"
        ):
            return f"an outside agent's review requested changes on {target}"
    for comment in comments:
        body = str(comment.get("body") or "")
        if (
            verdicts.owner_authored(comment, owner)
            and (verdicts.names_head(body, head) if head else verdicts.SHA.search(body))
            and f"{policy.MARKER_PREFIX}-factory-" not in body
            and verdicts.verdict_of(body) == "changes-requested"
        ):
            return f"an outside agent's summary requested changes on {target}"
    for body in policy.controller_comment_bodies(comments):
        for line in body.splitlines():
            marker = policy.REVIEW_MARKER_RE.match(line.strip())
            if (
                marker
                and (marker["head"] == head if head else marker["pr"] == str(pr))
                and marker["verdict"] in ({"repair"} if head else {"repair", "reject"})
            ):
                return f"a factory reviewer requested repair on {target}"
            legacy = LEGACY_REPAIR.search(line)
            if legacy and (not head or legacy["head"] == head):
                return f"a factory reviewer requested changes on {target}"
    return ""
