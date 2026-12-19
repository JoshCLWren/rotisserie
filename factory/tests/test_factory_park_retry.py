"""A parked PR is resolved without ever being closed: salvage or an operator note."""

from __future__ import annotations

import importlib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import factory_item_loop as loop
import factory_self_heal as heal
import factory_self_heal_loops as loops
import factory_self_heal_park_retry as retry
import factory_self_heal_rules as rules
import pytest
from tests.test_factory_item_loop import HEAD, heal_budget

from tests import turso_support as support

events = importlib.import_module("factory_turso_events")

PR, ISSUE = 12, 40
BRANCH = f"factory/7-{ISSUE}-normalize"


@pytest.fixture(params=support.kinds())
def env(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(loops, "incident_pulls", lambda *_a: frozenset())
    with support.bound(request.param, tmp_path / "state.sqlite", monkeypatch) as (db, repo):
        yield db, repo


def files(count: int = 10, lines: int = 100) -> list[dict[str, Any]]:
    """A PR file list; the default is large enough to be a failed attempt."""
    return [
        {
            "filename": f"frontend/src/file{index}.tsx",
            "additions": lines // 2,
            "deletions": lines // 2,
        }
        for index in range(count)
    ]


class Hub:
    def __init__(
        self,
        repo: str,
        issue_labels: tuple[str, ...] = ("factory", "factory:unowned", "factory:review"),
        issue_state: str = "open",
        pr_files: list[dict[str, Any]] | None = None,
    ) -> None:
        self.repo = repo
        self.writes: list[tuple[str, tuple[str, ...], Any]] = []
        self.issue_labels = issue_labels
        self.issue_state = issue_state
        self.pr_files = files() if pr_files is None else pr_files

    def api(self, path: str, *args: str, payload: object | None = None) -> Any:
        if not args and path == f"issues/{ISSUE}":
            return {
                "number": ISSUE,
                "state": self.issue_state,
                "labels": [{"name": name} for name in self.issue_labels],
            }
        if not args and path.startswith("pulls/") and path.endswith("/files?per_page=100"):
            return self.pr_files
        if not args:
            return {
                "number": ISSUE,
                "state": self.issue_state,
                "labels": [{"name": name} for name in self.issue_labels],
            }
        self.writes.append((path, args, payload))
        return {}

    def comments(self, number: int) -> list[dict[str, Any]]:
        return []

    def graphql(self, query: str, **variables: object) -> dict[str, Any]:
        raise AssertionError(query)

    def paths(self) -> list[str]:
        return [path for path, _args, _payload in self.writes]


def pull(*labels: str, merge_state: str = "MERGEABLE") -> dict[str, Any]:
    names = ["factory", "factory:unowned", "factory:review", "factory:parked", *labels]
    return {
        "number": PR,
        "title": "Normalize the API key",
        "body": f"Closes #{ISSUE}",
        "html_url": f"https://github.com/o/r/pull/{PR}",
        "head": {"sha": HEAD, "ref": BRANCH},
        "mergeStateStatus": merge_state,
        "labels": [{"name": name} for name in names],
    }


def failed_runs(repo: str, pr: int = PR, count: int = loop.RUNS, head: str = HEAD) -> None:
    """Counted no-change worker runs that name one current commit."""
    worker = support.uncapped_workers(1)[0]
    events.record_events(
        repo,
        [
            {
                "event_type": "worker_failed",
                "event_id": f"runtime:{pr}-{n}",
                "worker": worker,
                "run_id": f"{pr}-{n}",
                "source": "nvidia",
                "model": "moonshotai/kimi-k3.1-pro",
                "outcome_class": "work_failure",
                "selected_kind": "pr",
                "selected_number": str(pr),
                "action_kind": "review",
                "review_head": head,
            }
            for n in range(count)
        ],
    )


def park(db: Any, repo: str, hours: float, *, runs: int = loop.RUNS) -> None:
    heal.LedgerStore(repo).record(
        [
            heal.event(
                kind=rules.LOOP_PARKED,
                pr=PR,
                head=HEAD,
                ref="review-x",
                text="4 of 4 worker runs changed nothing.",
                stage="factory:review",
            )
        ]
    )
    age(db, repo, rules.LOOP_PARKED, hours)
    if runs:
        failed_runs(repo, count=runs)


def age(db: Any, repo: str, kind: str, hours: float) -> None:
    db.batch(
        [
            (
                "UPDATE factory_state_events SET created_at = created_at - :s"
                " WHERE repo = :repo AND detail ->> 'kind' = :kind",
                {"s": int(hours * 3600), "repo": repo, "kind": kind},
            )
        ]
    )


def sweep(repo: str, hub: Hub | None = None, *labels: str) -> tuple[Hub, list[dict[str, Any]]]:
    hub = hub or Hub(repo)
    found = retry.resolve_long_parks(hub, heal.LedgerStore(repo), [pull(*labels)], heal_budget())
    return hub, found


def written(hub: Hub, path: str) -> Any:
    return next(payload for at, _args, payload in hub.writes if at == path)


def test_a_fresh_park_is_left_open_with_an_operator_note(env) -> None:
    db, repo = env
    park(db, repo, 0)
    hub, found = sweep(repo)
    assert found[0]["status"] == "parked" and found[0]["head"] == HEAD
    assert "left it open" in found[0]["text"] and "baste close" in found[0]["text"]
    assert "baste reopen" in found[0]["text"]
    assert "4 of 4 worker runs changed nothing." in found[0]["text"]
    assert f"pulls/{PR}" not in hub.paths()
    assert hub.writes == []


def test_an_owner_override_keeps_the_pr_open(env) -> None:
    db, repo = env
    park(db, repo, 0)
    hub, found = sweep(repo, None, "factory:override")
    assert hub.writes == [] and found == [{"pr": PR, "status": "owner"}]


@pytest.mark.parametrize(("login", "kept"), [("owner", True), ("github-actions[bot]", False)])
def test_an_owner_authored_pr_stays_open(env, login: str, kept: bool) -> None:
    db, repo = env
    park(db, repo, 0)
    row = {**pull(), "user": {"login": repo.split("/")[0] if login == "owner" else login}}
    hub = Hub(repo)
    found = retry.resolve_long_parks(hub, heal.LedgerStore(repo), [row], heal_budget())
    assert f"pulls/{PR}" not in hub.paths()
    if kept:
        assert found == [{"pr": PR, "status": "owner"}]


def test_a_pushed_head_is_no_longer_parked(env) -> None:
    db, repo = env
    park(db, repo, 0)
    hub = Hub(repo)
    moved = {**pull(), "head": {"sha": "e" * 40, "ref": BRANCH}}
    found = retry.resolve_long_parks(hub, heal.LedgerStore(repo), [moved], heal_budget())
    assert found == [] and hub.writes == []


def test_a_closed_issue_is_noted_but_not_closed(env) -> None:
    db, repo = env
    park(db, repo, 0)
    hub, found = sweep(repo, Hub(repo, issue_state="closed"))
    assert found[0]["status"] == "parked"
    assert found[0]["reason"] == "the linked issue is already closed"
    assert f"pulls/{PR}" not in hub.paths()


def test_a_small_real_diff_releases_the_park_for_a_targeted_repair(env) -> None:
    db, repo = env
    park(db, repo, 0)
    hub = Hub(repo, pr_files=files(2, 10))
    found = retry.resolve_long_parks(
        hub, heal.LedgerStore(repo), [pull(merge_state="CONFLICTING")], heal_budget()
    )
    assert found[0]["status"] == "salvaged" and found[0]["action"] == "merge-conflict"
    assert f"pulls/{PR}" not in hub.paths()
    labels = written(hub, f"issues/{PR}/labels")["labels"]
    assert "factory:parked" not in labels and "factory:merge-conflict" in labels
    assert retry.evidence(repo)["retries"][PR] == 1


def test_a_second_park_after_salvage_is_noted_not_closed(env) -> None:
    db, repo = env
    park(db, repo, 0)
    small = Hub(repo, pr_files=files(2, 10))
    retry.resolve_long_parks(
        small, heal.LedgerStore(repo), [pull(merge_state="CONFLICTING")], heal_budget()
    )
    heal.LedgerStore(repo).record(
        [
            heal.event(
                kind=rules.LOOP_PARKED,
                pr=PR,
                head=HEAD,
                ref="review-y",
                text="4 of 4 worker runs changed nothing.",
                stage="factory:review",
            )
        ]
    )
    hub = Hub(repo, pr_files=files(2, 10))
    found = retry.resolve_long_parks(
        hub, heal.LedgerStore(repo), [pull(merge_state="CONFLICTING")], heal_budget()
    )
    assert found[0]["status"] == "parked"
    assert found[0]["reason"] == "a salvage retry already ran"
    assert f"pulls/{PR}" not in hub.paths()


def test_unreadable_issue_state_preserves_the_park(env) -> None:
    db, repo = env
    park(db, repo, 0)
    hub = Hub(repo, issue_state="")
    found = retry.resolve_long_parks(hub, heal.LedgerStore(repo), [pull()], heal_budget())
    assert found == [
        {"pr": PR, "status": "preserve", "reason": "linked issue state unreadable"}
    ]
    assert hub.writes == []


def test_the_sweep_reports_one_park_per_sweep(env) -> None:
    db, repo = env
    numbers = (12, 13, 14, 15)
    heal.LedgerStore(repo).record(
        [
            heal.event(kind=rules.LOOP_PARKED, pr=n, head=HEAD, ref="review-x", text="t",
                       stage="factory:review")
            for n in numbers
        ]
    )
    for n in numbers:
        failed_runs(repo, n)
    hub = Hub(repo)
    pulls = [{**pull(), "number": n} for n in numbers]
    found = retry.resolve_long_parks(hub, heal.LedgerStore(repo), pulls, heal_budget())
    assert [row["status"] for row in found] == ["parked"] * len(numbers)
    assert hub.writes == []


def test_the_park_time_is_the_head_it_judged(env) -> None:
    """The note names the current head; a park for another head is not due at all."""
    db, repo = env
    park(db, repo, 0)
    hub = Hub(repo)
    row = {**pull(), "head": {"sha": "b" * 40, "ref": BRANCH}}
    found = retry.resolve_long_parks(hub, heal.LedgerStore(repo), [row], heal_budget())
    assert found == [] and hub.writes == []


def test_now_is_accepted_for_callers_that_pass_it(env) -> None:
    db, repo = env
    park(db, repo, 0)
    hub = Hub(repo)
    found = retry.resolve_long_parks(
        hub,
        heal.LedgerStore(repo),
        [pull()],
        heal_budget(),
        now=datetime.now(UTC),
    )
    assert found[0]["status"] == "parked"
