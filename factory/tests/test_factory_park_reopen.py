"""A reopen or a push ends the evidence a self-heal park would close a PR on.

comic-pile #6726 is the incident: the sweep closed it as a failed attempt at
02:41:41 on head ``6496c92f8509``. Its owner reopened that same, never-reviewed
head at 02:56:54 and said so. The sweep closed it again at 03:06:39 with the
identical reason, because the closure was keyed to the moment of the decision
rather than the head it judged.
"""

from __future__ import annotations

import importlib
from pathlib import Path
from typing import Any

import factory_item_loop as loop
import factory_self_heal as heal
import factory_self_heal_loops as loops
import factory_self_heal_rules as rules
import pytest
from tests.test_factory_item_loop import HEAD, heal_budget

from tests import turso_support as support

events = importlib.import_module("factory_turso_events")

PR, ISSUE = 5766, 40


@pytest.fixture(params=support.kinds())
def env(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(loops, "incident_pulls", lambda *_a: frozenset())
    with support.bound(request.param, tmp_path / "state.sqlite", monkeypatch) as (db, repo):
        yield db, repo


def pull() -> dict[str, Any]:
    return {
        "number": PR,
        "title": "Normalize the API key at one boundary",
        "body": f"Closes #{ISSUE}",
        "head": {"sha": HEAD},
        "labels": [{"name": name} for name in ("factory", "factory:unowned", "factory:review")],
        "user": {"login": "github-actions[bot]"},
    }


class Hub:
    """The store-backed sweep for this test's synthetic repository."""

    def __init__(self, repo: str) -> None:
        self.repo = repo
        self.writes: list[tuple[str, Any]] = []

    def api(self, path: str, *args: str, payload: object | None = None) -> Any:
        if path == f"issues/{ISSUE}" and not args:
            return {
                "number": ISSUE,
                "state": "open",
                "labels": [{"name": "factory"}, {"name": "factory:unowned"}],
            }
        if not args:
            return {}
        self.writes.append((path, payload))
        return {}

    def comments(self, number: int) -> list[dict[str, Any]]:
        return []


def failed_reviews(repo: str, count: int, *, head: str = HEAD) -> None:
    """Worker review runs that changed nothing, recorded at one exact head."""
    worker = support.uncapped_workers(1)[0]
    events.record_events(
        repo,
        [
            {
                "event_type": "worker_failed",
                "event_id": f"runtime:{700 + n}",
                "worker": worker,
                "run_id": str(700 + n),
                "source": "nvidia",
                "model": "moonshotai/kimi-k3.1-pro",
                "outcome_class": "work_failure",
                "selected_kind": "pr",
                "selected_number": str(PR),
                "action_kind": "review",
                "review_head": head,
            }
            for n in range(count)
        ],
    )


def requeues(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        loops.disposition,
        "choose",
        lambda _evidences: {
            PR: loops.disposition.Disposition(loops.disposition.REQUEUE, 0.9, "jev")
        },
    )


def test_a_reopened_pr_is_not_closed_again_by_the_next_disposition(env, monkeypatch) -> None:
    """PR #6726: closed at 02:41, reopened by its owner at 02:56 on the same
    never-reviewed head, and closed again at 03:06 with the identical reason."""
    _, repo = env
    requeues(monkeypatch)
    failed_reviews(repo, loop.RUNS)
    hub = Hub(repo)
    first = loops.park_loops(hub, heal.LedgerStore(repo), [pull()], heal_budget())
    assert first[0]["kind"] == rules.PARK_CLOSED
    again = loops.park_loops(hub, heal.LedgerStore(repo), [pull()], heal_budget())
    assert again == [
        {
            "pr": PR,
            "status": "reopened after closure",
            "reason": "reopened after closure",
            "head": HEAD,
        }
    ]
    assert [path for path, _payload in hub.writes].count(f"pulls/{PR}") == 1


def test_a_moved_head_is_not_closed_on_the_old_heads_evidence(env, monkeypatch) -> None:
    _, repo = env
    requeues(monkeypatch)
    failed_reviews(repo, loop.RUNS, head="a" * 40)
    hub = Hub(repo)
    found = loops.park_loops(hub, heal.LedgerStore(repo), [pull()], heal_budget())
    assert found == [] and hub.writes == []
