"""One decision decides a self-heal closure, and every unknown blocks it.

A park is not permission. The exact head, the configured no-change runs, the
absence of any later review or human comment, and the absence of an earlier
closure at this head must all be proven; a missing or unreadable fact is never
treated as silence.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import factory_item_loop as loop
import factory_review_engagement as engagement
import pytest

PR = 12
HEAD = "a" * 40
OTHER = "b" * 40
NOW = datetime(2026, 12, 14, 6, 0, tzinfo=UTC)
SINCE = NOW - timedelta(hours=3)
NEEDED = 4


def run(
    head: str = HEAD,
    *,
    minutes: int = 10,
    outcome: str = "work_failure",
    delivered: bool = False,
) -> loop.Run:
    return loop.Run(
        at=NOW - timedelta(minutes=minutes),
        kind="review",
        model="m",
        outcome=outcome,
        delivered=delivered,
        head=head,
    )


def ticket(**fields: object) -> engagement.Ticket:
    base: dict[str, object] = {
        "pr": PR,
        "head": HEAD,
        "park_at": SINCE,
        "park_heads": frozenset({HEAD}),
        "runs": tuple(run(minutes=10 + n) for n in range(NEEDED)),
        "needed_runs": NEEDED,
        "closed_heads": frozenset(),
        "activity": (),
    }
    return engagement.Ticket(**{**base, **fields})  # type: ignore[arg-type]


def test_a_proven_quiet_park_may_close() -> None:
    assert engagement.may_close_without_human(ticket())


@pytest.mark.parametrize(
    "fields",
    [
        {"park_at": None},
        {"park_heads": frozenset()},
        {"park_heads": frozenset({OTHER})},
        {"head": ""},
        {"runs": ()},
        {"runs": tuple(run(minutes=10 + n) for n in range(NEEDED - 1))},
        {"runs": tuple(run(OTHER, minutes=10 + n) for n in range(NEEDED))},
        {
            "runs": tuple(run(minutes=10 + n) for n in range(NEEDED - 1))
            + (run(minutes=2, delivered=True),)
        },
        {"needed_runs": 0},
        {"closed_heads": frozenset({(PR, HEAD)})},
        {"closed_heads": frozenset({(PR, "")})},
        {"activity": None},
        {
            "activity": (
                {
                    "user": {"login": "reviewer"},
                    "state": "APPROVED",
                    "submitted_at": (NOW - timedelta(hours=1)).isoformat(),
                },
            )
        },
        {
            "activity": (
                {
                    "user": {"login": "github-actions[bot]"},
                    "created_at": (NOW - timedelta(hours=1)).isoformat(),
                    "body": "<!-- factory-semantic-review-v1: broken -->",
                },
            )
        },
        {
            "activity": (
                {
                    "user": {"login": "owner", "type": "User"},
                    "created_at": (NOW - timedelta(hours=1)).isoformat(),
                    "body": "looking at this",
                },
            )
        },
    ],
    ids=[
        "missing-park",
        "no-park-heads",
        "park-for-another-head",
        "missing-head",
        "no-runs",
        "too-few-runs",
        "runs-at-another-head",
        "a-later-productive-run",
        "no-configured-runs",
        "already-closed-at-this-head",
        "an-old-closure-with-no-head",
        "unreadable-history",
        "formal-review-after-park",
        "unreadable-review-marker",
        "human-comment-after-park",
    ],
)
def test_any_unproven_or_later_activity_blocks(fields: dict[str, object]) -> None:
    assert not engagement.may_close_without_human(ticket(**fields))


def test_a_record_before_the_park_does_not_block() -> None:
    old = {
        "user": {"login": "reviewer"},
        "state": "CHANGES_REQUESTED",
        "submitted_at": (SINCE - timedelta(hours=1)).isoformat(),
    }
    assert engagement.may_close_without_human(ticket(activity=(old,)))


def test_bot_bookkeeping_after_the_park_does_not_block() -> None:
    import factory_self_heal_rules as rules

    body = rules.comment_body(
        kind=rules.LOOP_PARKED, pr=PR, head=HEAD, ref="review-x", text="Parked #12: retrying."
    )
    row = {
        "user": {"login": "github-actions[bot]", "type": "Bot"},
        "created_at": (NOW - timedelta(hours=1)).isoformat(),
        "body": body,
    }
    assert engagement.may_close_without_human(ticket(activity=(row,)))
