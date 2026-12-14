"""A park never closes on review evidence whose metadata is incomplete.

Absence of proof is not permission: a record with no head, no actor, no state
or an unreadable timestamp is UNKNOWN, and unknown preserves the PR exactly
like review activity does -- while a park with genuinely no review activity and
an unchanged head still closes.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import factory_self_heal_loops as loops
import factory_self_heal_rules as rules
import pytest
from tests.test_factory_item_loop import HEAD
from tests.test_factory_park_retry import Hub, park, sweep

from tests import turso_support as support

PR = 12


@pytest.fixture(params=support.kinds())
def env(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(loops, "incident_pulls", lambda *_a: frozenset())
    with support.bound(request.param, tmp_path / "state.sqlite", monkeypatch) as (db, repo):
        yield db, repo


@pytest.mark.parametrize(
    "incomplete",
    [
        {
            "user": {"login": "reviewer"},
            "author_association": "MEMBER",
            "state": "CHANGES_REQUESTED",
            "submitted_at": (datetime.now(UTC) - timedelta(hours=1)).isoformat(),
        },
        {
            "state": "CHANGES_REQUESTED",
            "commit_id": HEAD,
            "submitted_at": (datetime.now(UTC) - timedelta(hours=1)).isoformat(),
        },
        {
            "user": {"login": "reviewer"},
            "author_association": "MEMBER",
            "commit_id": HEAD,
            "submitted_at": (datetime.now(UTC) - timedelta(hours=1)).isoformat(),
        },
        {
            "user": {"login": "reviewer"},
            "author_association": "MEMBER",
            "state": "CHANGES_REQUESTED",
            "commit_id": HEAD,
            "created_at": "not-a-time",
        },
    ],
    ids=["no-head", "no-actor", "no-state", "unparseable-time"],
)
def test_an_incomplete_review_record_never_closes_the_park(env, incomplete) -> None:
    """Incomplete metadata is UNKNOWN, and unknown is not permission to close."""
    db, repo = env
    park(db, repo, 3)

    class Incomplete(Hub):
        def review_activity(self, number: int) -> list[dict[str, Any]]:
            rows = super().review_activity(number)
            return [*rows, incomplete] if number == PR else rows

    hub, found = sweep(repo, Incomplete(repo))
    assert found == [{"pr": PR, "status": "preserve", "reason": "closure not proven safe"}]
    assert f"pulls/{PR}" not in hub.paths()


def test_a_park_with_no_review_activity_still_closes_an_unchanged_head(env) -> None:
    """Fail closed on unknown evidence must not disable the legitimate park."""
    db, repo = env
    park(db, repo, 0)

    class Quiet(Hub):
        def review_activity(self, number: int) -> list[dict[str, Any]]:
            return []

    hub, found = sweep(repo, Quiet(repo))
    assert found[0]["kind"] == rules.PARK_CLOSED
    assert f"pulls/{PR}" in hub.paths()
