#!/usr/bin/env python3
"""Did anyone review this head? The one strict reader of review activity.

A park says the last runs changed nothing. Any review submitted at or after it
makes that premise false, whatever its verdict, so a closure must yield to it.
GitHub spreads that activity over three endpoints -- issue comments, review
submissions and inline review comments -- and a reader that sees only one can
report "no activity" while a reviewer is asking for repairs. The caller feeds
every record from all three here; this module never decides that a missing
endpoint means silence.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import UTC, datetime

import factory_review_policy as policy

# Review submission states that judge a head even when the body is empty.
JUDGING_STATES = frozenset({"APPROVED", "CHANGES_REQUESTED", "COMMENTED"})


def at_or_after(record: Mapping[str, object], since: datetime | None) -> bool:
    """Whether a record is known to be at or after ``since``; unknown is not."""
    if since is None:
        return True
    raw = str(record.get("created_at") or record.get("submitted_at") or "")
    if not raw:
        return False
    try:
        at = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return False
    return at.replace(tzinfo=at.tzinfo or UTC) >= since


def _kind(record: Mapping[str, object]) -> str:
    """Classify one REST record by the fields its endpoint actually returns."""
    if str(record.get("state") or "").upper() in {
        "APPROVED",
        "CHANGES_REQUESTED",
        "COMMENTED",
        "DISMISSED",
        "PENDING",
    }:
        return "review"
    if record.get("commit_id") and ("path" in record or "diff_hunk" in record):
        return "review_comment"
    return "comment"


def _trusted(record: Mapping[str, object]) -> tuple[str, str] | None:
    """The author when the record comes from an actor trusted to write markers."""
    if policy.performed_via_untrusted_app(record):
        return None
    user = record.get("user")
    if not isinstance(user, Mapping):
        return None
    login = str(user.get("login") or "")
    association = str(record.get("author_association") or "")
    if (
        login != policy.TRUSTED_COMMENT_LOGIN
        and association not in policy.TRUSTED_COMMENT_ASSOCIATIONS
    ):
        return None
    return login, association


def review_engagement(
    records: Iterable[Mapping[str, object]],
    *,
    pr: int,
    head: str,
    since: datetime | None = None,
) -> list[str]:
    """Trusted review activity at one exact head, at or after ``since``.

    Every shape of review activity counts, not only an approval: an approve,
    changes-requested or comment-only review submission, an inline review
    comment, and an issue comment. A repair, reject or changes-requested verdict
    says a reviewer judged this head, so a park's "nothing changed" premise is
    false. This only ever blocks a closure, so a trusted association is accepted
    here, not just the controller bot.
    """
    found: list[str] = []
    for record in records:
        if not isinstance(record, Mapping) or not at_or_after(record, since):
            continue
        trusted = _trusted(record)
        if trusted is None:
            continue
        login, association = trusted
        kind = _kind(record)
        commit = str(record.get("commit_id") or "")
        if kind != "comment" and (not head or commit != head):
            # A review is activity only on the exact head it names. A missing
            # commit id cannot be proven current, so it is not engagement.
            continue
        body = str(record.get("body") or "")
        first = body.splitlines()[0] if body else ""
        marker = policy.parse_review_marker(first)
        if marker:
            if int(marker["pr"]) == pr and marker["head"] == head:
                found.append(f"{marker['verdict']} by {marker['reviewer']}")
            continue
        state = str(record.get("state") or "").upper()
        if state in JUDGING_STATES:
            found.append(f"{state.lower().replace('_', ' ')} review by {login or association}")
            continue
        if state == "DISMISSED":
            continue
        if policy.has_actionable_review_findings(body):
            found.append(f"review by {login or association}")
    return found
