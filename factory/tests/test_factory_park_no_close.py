"""No input state makes the self-heal close a pull request.

The sweep has no close path left. This test drives the parked-PR resolution
through every state a closure heuristic used to trip on and fails loudly if a
`pulls/N` state change is ever written again.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import factory_self_heal as heal
import factory_self_heal_loops as loops
import factory_self_heal_park_retry as retry
import factory_self_heal_rules as rules
import pytest
from tests.test_factory_item_loop import heal_budget
from tests.test_factory_park_retry import Hub, failed_runs, park, pull

from tests import turso_support as support


class NoCloseHub(Hub):
    """A hub that fails the test if the sweep tries to close anything."""

    def api(self, path: str, *args: str, payload: object | None = None) -> Any:
        if path.startswith("pulls/") and isinstance(payload, dict):
            raise AssertionError(f"self-heal tried to change a pull request: {path} {payload}")
        return super().api(path, *args, payload=payload)


@pytest.fixture(params=support.kinds())
def env(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(loops, "incident_pulls", lambda *_a: frozenset())
    with support.bound(request.param, tmp_path / "state.sqlite", monkeypatch) as (db, repo):
        yield db, repo


@pytest.mark.parametrize(
    "state",
    [
        "no-park",
        "park-for-another-head",
        "repeated-no-change-runs",
        "missing-head-metadata",
        "unreadable-issue",
        "a-second-sweep",
    ],
)
def test_no_state_closes_a_pull_request(env, state: str) -> None:
    db, repo = env
    row = pull()
    hub = NoCloseHub(repo)
    if state == "no-park":
        failed_runs(repo)
    elif state == "park-for-another-head":
        park(db, repo, 0)
        row = {**row, "head": {"sha": "b" * 40, "ref": "factory/7-40-normalize"}}
    elif state == "repeated-no-change-runs":
        park(db, repo, 0)
    elif state == "missing-head-metadata":
        park(db, repo, 0)
        row = {**row, "head": {}}
    elif state == "unreadable-issue":
        park(db, repo, 0)
        hub = NoCloseHub(repo, issue_state="")
    elif state == "a-second-sweep":
        park(db, repo, 0)
        retry.resolve_long_parks(hub, heal.LedgerStore(repo), [row], heal_budget())

    found = retry.resolve_long_parks(hub, heal.LedgerStore(repo), [row], heal_budget())

    assert not [path for path in hub.paths() if path.startswith("pulls/")]
    assert all(row.get("kind") != rules.PARK_CLOSED for row in found)
