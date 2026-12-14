#!/usr/bin/env python3
"""Did anyone review this head? The one strict reader of review activity.

A park says the last runs changed nothing. Any review submitted at or after it
makes that premise false, whatever its verdict, so a closure must yield to it.
GitHub spreads that activity over three endpoints -- issue comments, review
submissions and inline review comments -- and a reader that sees only one can
report "no activity" while a reviewer is asking for repairs. The caller feeds
every record from all three here; this module never decides that a missing
endpoint means silence.

A record whose metadata is incomplete is UNKNOWN, never silence: a record with
no actor, no readable state, no head where a head is required, or a timestamp
that cannot be parsed proves nothing about this head. Unknown blocks a closure
exactly like activity, because absence of proof is not permission.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import UTC, datetime

import factory_review_policy as policy

# Review submission states that judge a head even when the body is empty.
JUDGING_STATES = frozenset({"APPROVED", "CHANGES_REQUESTED", "COMMENTED"})
REVIEW_STATES = JUDGING_STATES | {"DISMISSED", "PENDING"}
MARKER_PREFIX = "factory-semantic-review-v1:"

# One record's contribution to the closure decision.
ACTIVITY = "activity"  # a trusted actor engaged with this exact head
UNKNOWN = "unknown"  # metadata is missing or unreadable: do not close
SILENCE = "silence"  # provably not engagement with this head


def _moment(record: Mapping[str, object]) -> datetime | None:
    """The record's timestamp, or None when it is absent or unparseable."""
    raw = str(record.get("created_at") or record.get("submitted_at") or "")
    if not raw:
        return None
    try:
        at = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return at.replace(tzinfo=at.tzinfo or UTC)


def _kind(record: Mapping[str, object]) -> str | None:
    """Classify one REST record, or None when its endpoint shape is unreadable."""
    state = str(record.get("state") or "").upper()
    if state in REVIEW_STATES:
        return "review"
    if state or record.get("submitted_at"):
        return None  # a review whose state cannot be read
    if "path" in record or "diff_hunk" in record or record.get("commit_id"):
        return "review_comment"
    return "comment"


def _actor(record: Mapping[str, object]) -> tuple[str, str]:
    """``(ACTIVITY, author)`` for a trusted actor, else SILENCE or UNKNOWN."""
    if policy.performed_via_untrusted_app(record):
        return SILENCE, "untrusted app"
    user = record.get("user")
    if not isinstance(user, Mapping):
        return UNKNOWN, "no author"
    login = str(user.get("login") or "")
    if not login:
        return UNKNOWN, "no author login"
    association = str(record.get("author_association") or "")
    if (
        login != policy.TRUSTED_COMMENT_LOGIN
        and association not in policy.TRUSTED_COMMENT_ASSOCIATIONS
    ):
        return SILENCE, "untrusted author"
    return ACTIVITY, login or association


def classify(
    record: Mapping[str, object],
    *,
    pr: int,
    head: str,
    since: datetime | None = None,
) -> tuple[str, str]:
    """One review record's contribution to the closure decision.

    This is the only place the guard reads a record's fields, so no call site
    can fail open on a shape another call site handles: every missing or
    unreadable field that the decision depends on returns UNKNOWN.
    """
    if not isinstance(record, Mapping):
        return UNKNOWN, "not a record"
    kind = _kind(record)
    if kind is None:
        return UNKNOWN, "review without a readable state"
    actor, who = _actor(record)
    if actor != ACTIVITY:
        return actor, who
    at = _moment(record)
    raw = str(record.get("created_at") or record.get("submitted_at") or "")
    if at is None:
        if raw or since is not None:
            return UNKNOWN, "timestamp unreadable"
    elif since is not None and at < since:
        return SILENCE, "before the park"
    commit = str(record.get("commit_id") or "")
    if kind != "comment" and commit != head:
        if not commit:
            return UNKNOWN, "review without a head"
        return SILENCE, "another head"
    body = str(record.get("body") or "")
    first = body.splitlines()[0] if body else ""
    marker = policy.parse_review_marker(first)
    if marker:
        if int(marker["pr"]) == pr and marker["head"] == head:
            return ACTIVITY, f"{marker['verdict']} by {marker['reviewer']}"
        return SILENCE, "marker for another head"
    if MARKER_PREFIX in first and first.lstrip().startswith("<!--"):
        return UNKNOWN, "unreadable review marker"
    state = str(record.get("state") or "").upper()
    if state in JUDGING_STATES:
        return ACTIVITY, f"{state.lower().replace('_', ' ')} review by {who}"
    if state == "DISMISSED":
        return SILENCE, "dismissed"
    if policy.has_actionable_review_findings(body):
        return ACTIVITY, f"review by {who}"
    return SILENCE, "no engagement"


def review_engagement(
    records: Iterable[Mapping[str, object]],
    *,
    pr: int,
    head: str,
    since: datetime | None = None,
) -> list[str]:
    """Trusted review activity or unreadable review evidence at one exact head.

    Every shape of review activity counts, not only an approval: an approve,
    changes-requested or comment-only review submission, an inline review
    comment, and an issue comment. A repair, reject or changes-requested verdict
    says a reviewer judged this head, so a park's "nothing changed" premise is
    false. An UNKNOWN record is reported too: this only ever blocks a closure,
    and an unproven history is not "no review". A trusted association is
    accepted here, not just the controller bot.
    """
    found: list[str] = []
    for record in records:
        verdict, detail = classify(record, pr=pr, head=head, since=since)
        if verdict == ACTIVITY:
            found.append(detail)
        elif verdict == UNKNOWN:
            found.append(f"unknown review record: {detail}")
    return found
