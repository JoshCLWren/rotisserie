"""Bounded-concurrency coverage for doctor's `review deadlocks` check.

`stalls.scan` inspects each watched PR independently (one GraphQL
threads read per PR, plus comment pages for changes-requested PRs) on
the bounded `parallel_reads` pool. These tests pin the contract the
sequential loop had: identical stalls in pull order, identical fetch
set, earliest GitHubError surfaced in list order after the pool
drains, clone calls summed onto the base client, and the caller's
deadline propagated into each clone.
"""

from __future__ import annotations

import json
import threading
import time

import pytest

from rotisserie.factory_console.github import GitHub, GitHubError, GitHubTimeoutError, Obj
from rotisserie.factory_console.service import stalls
from rotisserie.factory_console.service.doctor_run import DEFAULT_WORKERS

REPO = "acme/widgets"


def _head(number: int) -> str:
    return f"{number:040d}"


def _pull(number: int, *labels: str) -> Obj:
    return {
        "number": number,
        "head": {"sha": _head(number)},
        "labels": [{"name": name} for name in ["factory", *labels]],
    }


def _answered(number: int) -> Obj:
    head = _head(number)
    return {
        "isResolved": False,
        "isOutdated": False,
        "path": "src/app.ts",
        "comments": {
            "pageInfo": {"hasNextPage": False},
            "nodes": [
                {
                    "url": "u1",
                    "body": "P0: never awaits",
                    "author": {"login": "greptile-apps", "__typename": "Bot"},
                    "commit": {"oid": head},
                },
                {
                    "url": f"r{number}",
                    "body": f"**Fixed** in `{head}` by Factory 100",
                    "author": {"login": "github-actions", "__typename": "User"},
                    "commit": {"oid": head},
                },
            ],
        },
    }


class Hub:
    """Scripted `gh` transport: per-PR delays, failure injection, concurrency tracking."""

    def __init__(
        self,
        *,
        delays: dict[tuple[str, int], float] | None = None,
        fail_threads: set[int] | None = None,
        fail_value: set[int] | None = None,
    ) -> None:
        self.routes: list[str] = []
        self.lock = threading.Lock()
        self.live = 0
        self.peak = 0
        self.delays = delays or {}
        self.fail_threads = fail_threads or set()
        self.fail_value = fail_value or set()

    def _enter(self, route: str) -> None:
        with self.lock:
            self.routes.append(route)
            self.live += 1
            self.peak = max(self.peak, self.live)

    def _exit(self) -> None:
        with self.lock:
            self.live -= 1

    def _sleep(self, kind: str, number: int) -> None:
        time.sleep(self.delays.get((kind, number), 0.01))

    def __call__(self, github: GitHub, args: list[str]) -> str:
        remaining = github._remaining()
        if remaining is not None and remaining <= 0:
            raise GitHubTimeoutError("timed out")
        github.calls += 1
        if "graphql" in args:
            number = int(next(arg.split("=", 1)[1] for arg in args if arg.startswith("number=")))
            route = f"graphql:{number}"
            self._enter(route)
            try:
                self._sleep("threads", number)
                if number in self.fail_value:
                    raise ValueError(f"bad json for #{number}")
                if number in self.fail_threads:
                    raise GitHubError(f"threads boom for #{number}")
                listing = {"pageInfo": {"hasNextPage": False}, "nodes": [_answered(number)]}
                return json.dumps(
                    {"data": {"repository": {"pullRequest": {"reviewThreads": listing}}}}
                )
            finally:
                self._exit()
                remaining = github._remaining()
                if remaining is not None and remaining <= 0:
                    raise GitHubTimeoutError("timed out")
        path = next(
            item
            for index, item in enumerate(args[1:], start=1)
            if not item.startswith("-") and args[index - 1] not in ("-f", "-F", "-X")
        ).removeprefix(f"repos/{REPO}/")
        self._enter(path)
        try:
            if "/comments" in path:
                number = int(path.split("/")[1])
                self._sleep("comments", number)
                return "[]"
            return "{}"
        finally:
            self._exit()


@pytest.fixture
def hub() -> Hub:
    return Hub()


@pytest.fixture
def wire(monkeypatch: pytest.MonkeyPatch, hub: Hub) -> None:
    monkeypatch.setattr(
        GitHub, "_run", lambda self, args, stdin=None, allow_exit_one=False: hub(self, list(args))
    )


def test_scan_keeps_pull_order_under_staggered_completion(hub: Hub, wire: None) -> None:
    pulls = [
        _pull(303, "factory:review"),
        _pull(301, "factory:review"),
        _pull(302, "factory:review"),
    ]
    hub.delays = {("threads", 303): 0.3, ("threads", 301): 0.05, ("threads", 302): 0.15}
    found = stalls.scan(GitHub(REPO), pulls)
    assert [stall.pr for stall in found] == [303, 301, 302]
    assert [stall.url for stall in found] == ["r303", "r301", "r302"]
    assert all(stall.kind == "answered-thread" for stall in found)


def test_scan_fetch_set_and_call_total_match_sequential_shape(
    monkeypatch: pytest.MonkeyPatch, hub: Hub, wire: None
) -> None:
    pulls = [
        _pull(301, "factory:review"),
        _pull(302, "factory:changes-requested"),
        _pull(303, "factory:review"),
        _pull(304, "bug"),  # unwatched stage: no reads
    ]
    github = GitHub(REPO)
    found = stalls.scan(github, pulls)
    assert [stall.pr for stall in found] == [301, 302, 303]
    # One threads read per watched PR; comment pages only for the
    # changes-requested PR; nothing for the unwatched row.
    assert sorted(r for r in hub.routes if r.startswith("graphql:")) == [
        "graphql:301",
        "graphql:302",
        "graphql:303",
    ]
    assert [r for r in hub.routes if "/comments" in r] == [
        "issues/302/comments?per_page=100&page=1"
    ]
    assert github.calls == len(hub.routes)


def test_earliest_watch_error_surfaces_after_the_pool_drains(hub: Hub, wire: None) -> None:
    pulls = [
        _pull(301, "factory:review"),
        _pull(302, "factory:review"),
        _pull(303, "factory:review"),
    ]
    hub.fail_threads = {302}
    hub.delays = {("threads", 303): 0.05}
    github = GitHub(REPO)
    with pytest.raises(GitHubError, match="threads boom for #302"):
        stalls.scan(github, pulls)
    # PR #303 was still fetched despite #302 failing (drain, then raise).
    assert "graphql:303" in hub.routes
    assert github.calls == len(hub.routes)


def test_earliest_github_error_beats_a_later_value_error(hub: Hub, wire: None) -> None:
    pulls = [_pull(number, "factory:review") for number in (301, 302, 303)]
    hub.fail_threads = {302}
    hub.fail_value = {303}
    hub.delays = {("threads", 303): 0.0, ("threads", 302): 0.2}
    github = GitHub(REPO)
    with pytest.raises(GitHubError, match="threads boom for #302"):
        stalls.scan(github, pulls)
    # Counters summed back even though an exception is re-raised.
    assert github.calls == len(hub.routes)


def test_earliest_value_error_beats_a_later_github_error(hub: Hub, wire: None) -> None:
    pulls = [_pull(number, "factory:review") for number in (301, 302, 303)]
    hub.fail_value = {302}
    hub.fail_threads = {303}
    hub.delays = {("threads", 303): 0.0, ("threads", 302): 0.2}
    github = GitHub(REPO)
    with pytest.raises(ValueError, match="bad json for #302"):
        stalls.scan(github, pulls)
    assert github.calls == len(hub.routes)


def test_worker_bound_and_overlap(hub: Hub, wire: None) -> None:
    pulls = [_pull(number, "factory:review") for number in range(301, 313)]
    hub.delays = {("threads", number): 0.2 for number in range(301, 313)}
    found = stalls.scan(GitHub(REPO), pulls)
    assert len(found) == 12
    assert hub.peak <= DEFAULT_WORKERS
    assert hub.peak >= 2


def test_parent_deadline_is_propagated_into_clone_budgets(hub: Hub, wire: None) -> None:
    pulls = [_pull(301, "factory:review"), _pull(302, "factory:review")]
    hub.delays = {("threads", 301): 0.3, ("threads", 302): 0.3}
    github = GitHub(REPO)
    with github.bounded(0.05), pytest.raises(GitHubTimeoutError):
        stalls.scan(github, pulls)
