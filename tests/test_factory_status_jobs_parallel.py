"""Status session-start reads: parallel jobs fetches, sequential semantics.

``current_work`` used to fetch each held run's jobs one after another to
find when its model session began. The reads are independent per run, so
they now run on a bounded pool over per-task client clones — same fetch
set, same per-run failure isolation, same output order — while a shared
run (an issue and its PR held together) is still fetched only once.
"""

from __future__ import annotations

import json
import re
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import pytest

from rotisserie.factory_console.github import JSON, GitHub, GitHubError
from rotisserie.factory_console.work import SESSION_JOBS_WORKERS, Item, current_work

REPO = "acme/widgets"
BASE = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)


def stamp(hours: int) -> str:
    return (BASE + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


def session_stamp(run_id: int) -> datetime:
    return BASE + timedelta(hours=run_id)


@dataclass
class Fake:
    """Scripted ``gh api`` responses; records jobs reads and their overlap."""

    routes: dict[str, JSON | Callable[[list[str]], JSON]] = field(default_factory=dict)
    jobs_delay: dict[int, float] = field(default_factory=dict)
    jobs_fail: set[int] = field(default_factory=set)
    calls: list[list[str]] = field(default_factory=list)
    jobs_requests: list[int] = field(default_factory=list)
    max_active: int = 0
    _active: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def __call__(self, github: GitHub, args: Sequence[str], *, stdin: str | None = None) -> str:
        argv = list(args)
        self.calls.append(argv)
        if argv[0] != "api":
            return ""
        path = next(
            item
            for index, item in enumerate(argv[1:], start=1)
            if not item.startswith("-") and argv[index - 1] not in ("-f", "--method")
        )
        jobs = re.search(r"actions/runs/(\d+)/jobs", path)
        if jobs:
            return self._jobs(int(jobs.group(1)))
        for pattern, value in self.routes.items():
            if re.search(pattern, path):
                found = value(argv) if callable(value) else value
                return json.dumps(found)
        return json.dumps({})

    def _jobs(self, run_id: int) -> str:
        with self._lock:
            self.jobs_requests.append(run_id)
            self._active += 1
            self.max_active = max(self.max_active, self._active)
        try:
            delay = self.jobs_delay.get(run_id, 0.0)
            if delay:
                time.sleep(delay)
            if run_id in self.jobs_fail:
                raise GitHubError(f"jobs read failed for run {run_id}")
            return json.dumps(
                {
                    "jobs": [
                        {
                            "id": 9000 + run_id,
                            "name": "run / factory",
                            "status": "completed",
                            "steps": [
                                {
                                    "name": "Run continuous fixed-model factory session",
                                    "status": "completed",
                                    "conclusion": "success",
                                    "started_at": stamp(run_id),
                                }
                            ],
                        }
                    ]
                }
            )
        finally:
            with self._lock:
                self._active -= 1


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> Fake:
    found = Fake()
    monkeypatch.setattr(
        GitHub,
        "_run",
        lambda self, args, stdin=None, allow_exit_one=False: found(self, args),
    )
    return found


def stub_work(
    fake: Fake,
    workers: Sequence[tuple[str, int, int]],
    *,
    extra_items: Sequence[dict[str, object]] = (),
) -> None:
    """Held items (worker, item number, run id) plus shared-run extras."""
    rows: list[dict[str, object]] = list(extra_items)
    for worker, number, _run_id in workers:
        rows.append(
            {
                "number": number,
                "title": f"Item {number}",
                "labels": [{"name": f"factory:{worker}"}],
                "updated_at": stamp(0),
                "html_url": f"https://github.com/{REPO}/issues/{number}",
            }
        )
    fake.routes[r"issues\?state=open&per_page=100&page=1&sort=updated"] = rows
    fake.routes[r"runs\?status=in_progress"] = {
        "workflow_runs": [
            {
                "id": run_id,
                "display_title": f"Factory {worker} · auto · fixed-model entry",
                "status": "in_progress",
                "run_started_at": stamp(index),
                "html_url": f"https://github.com/{REPO}/actions/runs/{run_id}",
            }
            for index, (worker, _number, run_id) in enumerate(workers)
        ]
    }
    fake.routes[r"runs\?status=queued"] = {"workflow_runs": []}


WORKERS = [(f"worker-{index}", 100 + index, 101 + index) for index in range(4)]


def by_number(work: list[Item]) -> dict[int, Item]:
    return {item.number: item for item in work}


def start_of(work: list[Item], number: int) -> datetime | None:
    run = by_number(work)[number].run
    assert run is not None
    return run.coding_since


def test_session_starts_stay_mapped_to_their_runs_under_staggered_completion(
    fake: Fake,
) -> None:
    stub_work(fake, WORKERS)
    # The first-listed run finishes last; completion order must not leak
    # into who gets which start time.
    fake.jobs_delay = {101: 0.30, 102: 0.20, 103: 0.10, 104: 0.0}

    work = current_work(GitHub(REPO))

    assert [item.number for item in work] == [100, 101, 102, 103]
    for _worker, number, run_id in WORKERS:
        assert start_of(work, number) == session_stamp(run_id)
    assert sorted(fake.jobs_requests) == [101, 102, 103, 104]


def test_one_runs_jobs_error_is_isolated_like_the_sequential_read(fake: Fake) -> None:
    stub_work(fake, WORKERS)
    fake.jobs_fail = {103}

    work = current_work(GitHub(REPO))

    # Yesterday's behaviour: the failed read leaves coding_since unset and
    # every other item is unaffected; the read itself never propagates.
    assert start_of(work, 102) is None
    for number, run_id in ((100, 101), (101, 102), (103, 104)):
        assert start_of(work, number) == session_stamp(run_id)


def test_worker_bound_is_enforced_and_the_pool_actually_overlaps(fake: Fake) -> None:
    workers = [(f"worker-{index}", 200 + index, 201 + index) for index in range(8)]
    stub_work(fake, workers)
    fake.jobs_delay = {run_id: 0.25 for _w, _n, run_id in workers}

    work = current_work(GitHub(REPO))

    assert len(work) == 8
    assert fake.max_active <= SESSION_JOBS_WORKERS
    assert fake.max_active >= 2
    assert sorted(fake.jobs_requests) == [run_id for _w, _n, run_id in workers]


def test_a_shared_run_is_fetched_once_and_the_fetch_set_is_unchanged(fake: Fake) -> None:
    shared = {
        "number": 301,
        "title": "The shared run's pull request",
        "pull_request": {},
        "labels": [{"name": "factory:worker-0"}],
        "updated_at": stamp(0),
        "html_url": f"https://github.com/{REPO}/pull/301",
    }
    stub_work(fake, WORKERS[:2], extra_items=[shared])

    work = current_work(GitHub(REPO))

    # Worker-0 holds item 100 and PR 301 on the same run: one fetch for
    # the distinct run id, both items see the same session start.
    assert sorted(fake.jobs_requests) == [101, 102]
    items = by_number(work)
    assert start_of(work, 100) == session_stamp(101)
    assert start_of(work, 301) == session_stamp(101)
    assert items[301].run is items[100].run


def test_without_session_no_jobs_are_read(fake: Fake) -> None:
    stub_work(fake, WORKERS)

    work = current_work(GitHub(REPO), with_session=False)

    assert fake.jobs_requests == []
    assert all(item.run is not None and item.run.coding_since is None for item in work)
