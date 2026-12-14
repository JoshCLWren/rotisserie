"""One strict predicate decides what a review record proves about a head.

An incomplete record is UNKNOWN, never silence: missing actor, state, head or an
unreadable timestamp must block a closure exactly like review activity does.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import factory_review_engagement as engagement
import factory_review_policy as policy
import pytest

PR = 12
HEAD = "a" * 40
OTHER = "b" * 40
NOW = datetime(2026, 12, 14, 6, 0, tzinfo=UTC)
SINCE = NOW - timedelta(hours=3)


def record(**fields: object) -> dict[str, object]:
    """A complete trusted review record at this head and after the park."""
    return {
        "user": {"login": "reviewer"},
        "author_association": "MEMBER",
        "state": "CHANGES_REQUESTED",
        "commit_id": HEAD,
        "submitted_at": (NOW - timedelta(hours=1)).isoformat(),
        "body": "The null case is unhandled.",
        **fields,
    }


def classify(row: object, since: datetime | None = SINCE) -> tuple[str, str]:
    return engagement.classify(row, pr=PR, head=HEAD, since=since)  # type: ignore[arg-type]


def test_a_complete_record_is_activity_at_this_head() -> None:
    assert classify(record()) == (
        engagement.ACTIVITY,
        "changes requested review by reviewer",
    )
    assert engagement.review_engagement([record()], pr=PR, head=HEAD, since=SINCE)


@pytest.mark.parametrize(
    "row",
    [
        record(commit_id=""),
        record(commit_id=None),
        record(user=None),
        record(user={}),
        record(state=""),
        record(state="NOT-A-STATE"),
        record(submitted_at="not-a-time", created_at="not-a-time"),
        record(submitted_at=None, created_at=None),
        {
            "user": {"login": "reviewer"},
            "author_association": "MEMBER",
            "path": "src/key.py",
            "diff_hunk": "@@ -1 +1 @@",
            "body": "The null case is unhandled.",
        },
        {
            "user": {"login": "github-actions[bot]"},
            "body": policy.review_marker(
                pr=PR, head=HEAD, reviewer="8", producer="7", verdict="repair"
            )[:-20],
        },
        None,
    ],
    ids=[
        "empty-head",
        "null-head",
        "no-user",
        "no-login",
        "no-state",
        "unreadable-state",
        "unparseable-time",
        "no-time",
        "inline-comment-no-head",
        "malformed-marker",
        "not-a-mapping",
    ],
)
def test_an_incomplete_record_is_unknown_not_silence(row: object) -> None:
    verdict, _detail = classify(row)
    assert verdict == engagement.UNKNOWN
    found = engagement.review_engagement([row], pr=PR, head=HEAD, since=SINCE)  # type: ignore[list-item]
    assert found and found[0].startswith("unknown review record:")


def test_known_non_engagement_is_silence_not_unknown() -> None:
    old = record(submitted_at=(NOW - timedelta(hours=10)).isoformat())
    assert classify(old) == (engagement.SILENCE, "before the park")
    assert classify(record(commit_id=OTHER)) == (engagement.SILENCE, "another head")
    assert classify(record(state="DISMISSED")) == (engagement.SILENCE, "dismissed")
    assert classify(record(user={"login": "stranger"}, author_association="")) == (
        engagement.SILENCE,
        "untrusted author",
    )
    assert not engagement.review_engagement(
        [old, record(commit_id=OTHER)], pr=PR, head=HEAD, since=SINCE
    )


def test_without_a_park_boundary_a_missing_time_is_not_unknown() -> None:
    """The no-park path has no ``since``, so a record need not carry a time."""
    marker = policy.review_marker(pr=PR, head=HEAD, reviewer="8", producer="7", verdict="repair")
    row = {"user": {"login": "github-actions[bot]"}, "body": f"{marker}\nStill broken."}
    assert classify(row, since=None)[0] == engagement.ACTIVITY
