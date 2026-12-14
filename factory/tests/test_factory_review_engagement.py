"""One strict predicate decides what a review record proves about a closure.

An incomplete record is UNKNOWN, never silence: missing actor, state or
timestamp must block a closure exactly like review activity does. A record that
is provably before the park, or is factory bot bookkeeping, is silence.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import factory_review_engagement as engagement
import factory_review_policy as policy
import factory_self_heal_rules as rules
import pytest

PR = 12
HEAD = "a" * 40
NOW = datetime(2026, 12, 14, 6, 0, tzinfo=UTC)
SINCE = NOW - timedelta(hours=3)


def record(**fields: object) -> dict[str, object]:
    """A complete trusted review record at this head and after the park."""
    return {
        "user": {"login": "reviewer", "type": "User"},
        "author_association": "MEMBER",
        "state": "CHANGES_REQUESTED",
        "commit_id": HEAD,
        "submitted_at": (NOW - timedelta(hours=1)).isoformat(),
        "body": "The null case is unhandled.",
        **fields,
    }


def classify(row: object) -> tuple[str, str]:
    return engagement.classify(row, pr=PR, head=HEAD, since=SINCE)  # type: ignore[arg-type]


def test_a_complete_review_is_activity_whatever_its_verdict_or_head() -> None:
    assert classify(record()) == (engagement.ACTIVITY, "review by reviewer")
    assert classify(record(state="APPROVED"))[0] == engagement.ACTIVITY
    assert classify(record(state="DISMISSED"))[0] == engagement.ACTIVITY
    assert classify(record(commit_id="b" * 40))[0] == engagement.ACTIVITY


def test_the_newest_timestamp_is_the_one_read() -> None:
    """A review created earlier but submitted after the park is not old."""
    row = record(
        created_at=(NOW - timedelta(hours=10)).isoformat(),
        submitted_at=(NOW - timedelta(hours=1)).isoformat(),
    )
    assert classify(row)[0] == engagement.ACTIVITY


@pytest.mark.parametrize(
    "row",
    [
        record(user=None),
        record(user={}),
        record(state=""),
        record(state="NOT-A-STATE"),
        record(submitted_at="not-a-time"),
        record(submitted_at=None, created_at=None),
        record(created_at="not-a-time", submitted_at=None),
        {
            "user": {"login": "reviewer"},
            "path": "src/key.py",
            "diff_hunk": "@@ -1 +1 @@",
            "body": "The null case is unhandled.",
        },
        {
            "user": {"login": "github-actions[bot]"},
            "created_at": (NOW - timedelta(hours=1)).isoformat(),
            "body": policy.review_marker(
                pr=PR, head=HEAD, reviewer="8", producer="7", verdict="repair"
            )[:-20],
        },
        {
            "user": {"login": "someone"},
            "performed_via_github_app": {"slug": "a-worker-app"},
            "body": "looks fine",
        },
        None,
    ],
    ids=[
        "no-user",
        "no-login",
        "no-state",
        "unreadable-state",
        "unparseable-time",
        "no-time",
        "one-bad-time",
        "inline-comment-no-head",
        "malformed-marker",
        "untrusted-app",
        "not-a-mapping",
    ],
)
def test_an_incomplete_record_is_unknown_not_silence(row: object) -> None:
    assert classify(row)[0] == engagement.UNKNOWN


def test_known_non_engagement_is_silence_not_unknown() -> None:
    old = record(submitted_at=(NOW - timedelta(hours=10)).isoformat())
    assert classify(old) == (engagement.SILENCE, "before the park")
    bookkeeping = {
        "user": {"login": "github-actions[bot]", "type": "Bot"},
        "created_at": (NOW - timedelta(hours=1)).isoformat(),
        "body": rules.comment_body(
            kind=rules.LOOP_PARKED,
            pr=PR,
            head=HEAD,
            ref="review-x",
            text="Parked #12: 4 of 4 worker runs changed nothing.",
        ),
    }
    assert classify(bookkeeping)[0] == engagement.SILENCE


def test_timeline_events_are_read_by_who_caused_them() -> None:
    fresh = (NOW - timedelta(hours=1)).isoformat()
    reopened = {"event": "reopened", "actor": {"login": "owner"}, "created_at": fresh}
    bot_label = {
        "event": "labeled",
        "actor": {"login": "github-actions[bot]", "type": "Bot"},
        "label": {"name": "factory:parked"},
        "created_at": fresh,
    }
    human_request = {
        "event": "review_requested",
        "actor": {"login": "owner", "type": "User"},
        "created_at": fresh,
    }
    old = {**reopened, "created_at": (NOW - timedelta(hours=10)).isoformat()}
    assert classify(reopened)[0] == engagement.ACTIVITY
    assert classify(human_request)[0] == engagement.ACTIVITY
    assert classify(bot_label)[0] == engagement.SILENCE
    assert classify(old)[0] == engagement.SILENCE


def test_any_other_comment_after_the_park_is_activity() -> None:
    """Only self-heal bookkeeping is ignored; a bot comment is still a comment."""
    bot = {
        "user": {"login": "some-bot[bot]", "type": "Bot"},
        "created_at": (NOW - timedelta(hours=1)).isoformat(),
        "body": "queued",
    }
    assert classify(bot)[0] == engagement.ACTIVITY


def test_a_human_comment_after_the_park_is_activity_even_without_findings() -> None:
    owner = {
        "user": {"login": "owner", "type": "User"},
        "author_association": "OWNER",
        "created_at": (NOW - timedelta(hours=1)).isoformat(),
        "body": "I am looking at this.",
    }
    stranger = {
        "user": {"login": "stranger", "type": "User"},
        "created_at": (NOW - timedelta(hours=1)).isoformat(),
        "body": "+1",
    }
    assert classify(owner)[0] == engagement.ACTIVITY
    assert classify(stranger)[0] == engagement.ACTIVITY
