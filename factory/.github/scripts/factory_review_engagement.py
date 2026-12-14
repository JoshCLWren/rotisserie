#!/usr/bin/env python3
"""May self-heal close this PR without a human? The one strict reader of the evidence.

A park says the last runs changed nothing. That alone is not permission to close:
the park must name the exact current head, that head must carry the configured
number of consecutive no-change runs, no review activity of any kind may exist at
or after the park (a formal review in any state, a review comment, an issue
comment, a human comment), and the store must hold no closure at this head (one
does means a person reopened the PR). GitHub spreads that history over issue
comments, review submissions, inline review comments and timeline events, so
the caller feeds every record from all four. A missing endpoint, a short
pagination or a store error is not silence.

Every fact is three-valued. A record with incomplete metadata is UNKNOWN, never
silence: no actor, no readable state, no timestamp, or a shape that is not a
record. ``may_close_without_human`` returns false for ANY unknown, because
absence of proof is not permission.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime

import factory_item_loop as loop
import factory_review_policy as policy
import factory_self_heal_rules as heal_rules

# Review submission states, whether or not they judge a head.
REVIEW_STATES = frozenset({"APPROVED", "CHANGES_REQUESTED", "COMMENTED", "DISMISSED", "PENDING"})
MARKER_PREFIX = "factory-semantic-review-v1:"

# One record's contribution to the closure decision.
ACTIVITY = "activity"  # a reviewer engaged, whatever the verdict or head
UNKNOWN = "unknown"  # metadata is missing or unreadable: do not close
SILENCE = "silence"  # provably not engagement (before the park, bot bookkeeping)


@dataclass(frozen=True)
class Ticket:
    """Everything a closure decision reads, gathered once by the caller.

    ``activity`` is ``None`` when any of the three review endpoints could not be
    read. ``runs`` is the raw run evidence for the PR; the decision filters it.
    ``closed_heads`` is every head the factory already closed this PR at.
    """

    pr: int
    head: str
    park_at: datetime | None
    park_heads: frozenset[str]
    runs: tuple[loop.Run, ...]
    needed_runs: int
    closed_heads: frozenset[tuple[int, str]]
    activity: tuple[Mapping[str, object], ...] | None


def _moment(record: Mapping[str, object]) -> datetime | None:
    """The record's newest timestamp, or None when one is absent or unparseable.

    A review can carry ``created_at``, ``submitted_at`` and ``updated_at``; the
    later ones are when it became visible or was edited, so reading only the
    first would call a fresh review old. Any present but unreadable timestamp
    makes the whole record unknown.
    """
    found: list[datetime] = []
    for key in ("created_at", "submitted_at", "updated_at"):
        raw = str(record.get(key) or "")
        if not raw:
            continue
        try:
            at = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None
        found.append(at.replace(tzinfo=at.tzinfo or UTC))
    return max(found) if found else None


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


def classify(
    record: Mapping[str, object],
    *,
    pr: int,
    head: str,
    since: datetime,
) -> tuple[str, str]:
    """One review record's contribution to the closure decision.

    This is the only place the guard reads a record's fields. ``since`` is the
    park boundary and is never optional: there is no closure without a park.
    """
    if not isinstance(record, Mapping):
        return UNKNOWN, "not a record"
    at = _moment(record)
    if at is None:
        return UNKNOWN, "timestamp unreadable"
    if at < since:
        # Provably before the park, so it cannot be activity after it; no
        # other metadata is needed to know that.
        return SILENCE, "before the park"
    if "event" in record:
        # Issue timeline events share the read with the comment endpoints. A
        # reopen after the park is a person overriding the factory's closure,
        # and any other event a person caused (a review request, a label) is
        # engagement too. A bot's bookkeeping event is not.
        name = str(record.get("event") or "")
        if not name:
            return UNKNOWN, "event without a name"
        if name == "reopened":
            return ACTIVITY, "reopened"
        actor = record.get("actor")
        if not isinstance(actor, Mapping) or not str(actor.get("login") or ""):
            return UNKNOWN, "event without an actor"
        login = str(actor["login"])
        if str(actor.get("type") or "").lower() == "bot" or login.endswith("[bot]"):
            return SILENCE, f"event {name}"
        return ACTIVITY, f"{name} by {login}"
    kind = _kind(record)
    if kind is None:
        return UNKNOWN, "review without a readable state"
    if policy.performed_via_untrusted_app(record):
        return UNKNOWN, "untrusted app"
    user = record.get("user")
    if not isinstance(user, Mapping):
        return UNKNOWN, "no author"
    login = str(user.get("login") or "")
    if not login:
        return UNKNOWN, "no author login"
    # Any review activity at or after the park falsifies "nothing changed",
    # whatever its state or the head it names.
    if kind in ("review", "review_comment"):
        return ACTIVITY, f"review by {login}"
    body = str(record.get("body") or "")
    first = body.splitlines()[0] if body else ""
    marker = policy.parse_review_marker(first)
    if marker:
        if int(marker["pr"]) != pr or marker["head"] != head:
            return ACTIVITY, "review marker for another head"
        return ACTIVITY, f"{marker['verdict']} by {marker['reviewer']}"
    if MARKER_PREFIX in first and first.lstrip().startswith("<!--"):
        return UNKNOWN, "unreadable review marker"
    if heal_rules.parse_marker(body):
        # The park and closure bookkeeping are the only comments that do not
        # count; every other issue comment, human or bot, is activity.
        return SILENCE, "factory bookkeeping"
    return ACTIVITY, f"comment by {login}"


def may_close_without_human(ticket: Ticket) -> bool:
    """True only when every fact a closure needs is proven, never assumed.

    All four must hold, and each returns false when unknown:

    - a park names the exact current head;
    - the last configured number of counted runs at that head changed nothing;
    - no closure is recorded at this head (one means a person reopened it);
    - every review record is readable and provably silent since the park.
    """
    head = ticket.head
    if not head or ticket.park_at is None or head not in ticket.park_heads:
        return False
    recent = sorted(
        (run for run in ticket.runs if run.head == head and run.counted),
        key=lambda run: run.at,
    )
    if ticket.needed_runs < 1 or len(recent) < ticket.needed_runs:
        return False
    if any(not run.wasted for run in recent[-ticket.needed_runs :]):
        return False
    if (ticket.pr, head) in ticket.closed_heads:
        return False
    # An old closure that recorded no head cannot be ruled out for this one.
    if any(pr == ticket.pr and not closed for pr, closed in ticket.closed_heads):
        return False
    if ticket.activity is None:
        return False
    return all(
        classify(record, pr=ticket.pr, head=head, since=ticket.park_at)[0] == SILENCE
        for record in ticket.activity
    )
