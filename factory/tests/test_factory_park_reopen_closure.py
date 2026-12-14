"""A closure belongs to the head it judged, so a reopen is never closed twice."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import factory_self_heal as heal
import factory_self_heal_loops as loops
import factory_self_heal_rules as rules
import pytest
from tests.test_factory_item_loop import HEAD
from tests.test_factory_park_retry import Hub, age, park, sweep

from tests import turso_support as support

PR = 12


@pytest.fixture(params=support.kinds())
def env(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(loops, "incident_pulls", lambda *_a: frozenset())
    with support.bound(request.param, tmp_path / "state.sqlite", monkeypatch) as (db, repo):
        yield db, repo


def closed(db: Any, repo: str, *, head: str = HEAD, park: int = 1, hours: float = 1) -> None:
    """A closure the factory recorded at one head, older than the park's retry."""
    heal.LedgerStore(repo).record(
        [
            heal.event(
                kind=rules.PARK_CLOSED,
                pr=PR,
                head=head,
                ref=f"closed-{park}",
                text="Closed as a failed attempt.",
                park=park,
            )
        ]
    )
    age(db, repo, rules.PARK_CLOSED, hours)


def test_a_reopened_pr_is_not_closed_again(env) -> None:
    """comic-pile #6726 end to end: close, owner reopen with a comment, no second close."""
    db, repo = env
    park(db, repo, 3)
    first, closed_rows = sweep(repo)
    assert closed_rows[0]["kind"] == rules.PARK_CLOSED and f"pulls/{PR}" in first.paths()

    class Reopened(Hub):
        def review_activity(self, number: int) -> list[dict[str, Any]]:
            rows = super().review_activity(number)
            if number != PR:
                return rows
            return [
                *rows,
                {
                    "user": {"login": "owner", "type": "User"},
                    "author_association": "OWNER",
                    "created_at": (datetime.now(UTC) - timedelta(hours=1)).isoformat(),
                    "body": "I reopened this PR: nobody reviewed this head yet.",
                },
            ]

    reopened, found = sweep(repo, Reopened(repo))
    assert f"pulls/{PR}" not in reopened.paths()
    assert found == [{"pr": PR, "status": "preserve", "reason": "closure not proven safe"}]


def test_a_closure_at_the_current_head_is_never_repeated(env) -> None:
    """comic-pile #6726: the owner reopened the same unreviewed head at 02:56 and
    the sweep closed it again at 03:06 because the park id, not the head, changed."""
    db, repo = env
    park(db, repo, 3)
    closed(db, repo, park=1797216100, hours=1)
    hub, found = sweep(repo)
    assert found == [{"pr": PR, "status": "preserve", "reason": "closure not proven safe"}]
    assert f"pulls/{PR}" not in hub.paths()


def test_a_closure_at_an_older_head_does_not_block_the_current_one(env) -> None:
    db, repo = env
    park(db, repo, 3)
    closed(db, repo, head="e" * 40, hours=1)
    hub, found = sweep(repo)
    assert found[0]["kind"] == rules.PARK_CLOSED
    assert f"pulls/{PR}" in hub.paths()
