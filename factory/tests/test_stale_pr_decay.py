"""The re-age limit is a flat 12 hours for every open pull request."""

from __future__ import annotations

import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / ".github" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import stale_pr_decay  # noqa: E402

NOW = 1_800_000_000
HOUR = 3600


def pull(number: int, age: int, **extra: object) -> dict[str, object]:
    from datetime import UTC, datetime

    opened = datetime.fromtimestamp(NOW - age, UTC).isoformat().replace("+00:00", "Z")
    return {"number": number, "createdAt": opened, **extra}


def test_only_pulls_older_than_twelve_hours_are_named_oldest_first() -> None:
    pulls = [
        pull(1, 12 * HOUR),
        pull(2, 12 * HOUR + 1),
        pull(3, HOUR),
        pull(4, 40 * HOUR),
    ]
    rows = stale_pr_decay.stale_prs(pulls, now_epoch=NOW)
    assert [(row["pr"], row["age_seconds"]) for row in rows] == [
        (4, 40 * HOUR),
        (2, 12 * HOUR + 1),
    ]
    assert {row["status"] for row in rows} == {"stale-preserved"}


def test_a_slow_backlog_does_not_move_the_limit() -> None:
    slow = [pull(number, 90 * 24 * HOUR) for number in range(10, 60)]
    rows = stale_pr_decay.stale_prs([*slow, pull(1, 13 * HOUR)], now_epoch=NOW)
    assert rows[-1]["pr"] == 1


def test_labels_and_branch_names_do_not_hide_an_old_pull() -> None:
    pulls = [
        pull(1, 13 * HOUR, labels=[], headRefName="fix/by-a-chat-agent"),
        pull(2, 14 * HOUR, labels=[{"name": "agent:gone"}, {"name": "infrastructure"}]),
    ]
    assert [row["pr"] for row in stale_pr_decay.stale_prs(pulls, now_epoch=NOW)] == [2, 1]
