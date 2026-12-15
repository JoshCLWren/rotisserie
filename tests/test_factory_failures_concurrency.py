"""Bounded-concurrency coverage for `failures.worker_failures`.

The per-candidate reads (jobs, then annotations and the persist log)
run on one bounded pool with per-task GitHub clones. These tests pin
the contract the sequential implementation had: identical output
order, identical fetch set, and one candidate's failure isolated to
its own row.
"""

from __future__ import annotations

import threading
import time
from datetime import UTC, datetime
from typing import Any, cast

from rotisserie.factory_console.github import GitHub, GitHubError
from rotisserie.factory_console.service import failures
from rotisserie.factory_console.tracker import Tracker

REPO = "acme/widgets"
STEP = "Select execution candidate at dispatch time"
START = datetime(2026, 11, 24, tzinfo=UTC)


class Hub:
    """Failed runs whose reads sleep (staggered) and track live concurrency."""

    repo = REPO

    def __init__(
        self,
        *,
        count: int = 12,
        delays: dict[tuple[str, int], float] | None = None,
        fail_jobs: set[int] | None = None,
        fail_annotations: set[int] | None = None,
    ) -> None:
        self.routes: list[str] = []
        self.lock = threading.Lock()
        self.live = 0
        self.peak = 0
        self.delays = delays or {}
        self.fail_jobs = fail_jobs or set()
        self.fail_annotations = fail_annotations or set()
        self.runs: list[dict[str, Any]] = [
            {
                "id": run_id,
                "conclusion": "failure",
                "run_attempt": 1,
                "display_title": "Factory 7 · auto · fixed-model entry",
                "html_url": f"https://github.com/acme/widgets/actions/runs/{run_id}",
                "updated_at": f"2026-11-24T12:{run_id:02d}:00Z",
            }
            for run_id in range(1, count + 1)
        ]

    def _enter(self, route: str) -> None:
        with self.lock:
            self.routes.append(route)
            self.live += 1
            self.peak = max(self.peak, self.live)

    def _exit(self) -> None:
        with self.lock:
            self.live -= 1

    def _sleep(self, kind: str, run_id: int) -> None:
        time.sleep(self.delays.get((kind, run_id), 0.01))

    def repo_api(self, route: str, **_kwargs: Any) -> Any:
        self._enter(route)
        try:
            if route.startswith("check-runs/"):
                run_id = int(route.split("/")[1]) // 10
                self._sleep("annotations", run_id)
                if run_id in self.fail_annotations:
                    raise GitHubError("annotations boom")
                return [{"annotation_level": "failure", "message": f"error-{run_id}"}]
            run_id = int(route.split("/")[2])
            self._sleep("jobs", run_id)
            if run_id in self.fail_jobs:
                raise GitHubError("jobs boom")
            return {
                "jobs": [
                    {
                        "id": run_id * 10 + 1,
                        "name": "rotisserie / run / factory",
                        "conclusion": "failure",
                        "steps": [{"name": STEP, "conclusion": "failure"}],
                    },
                    {
                        "id": run_id * 10 + 2,
                        "name": "rotisserie / Persist trusted worker outcome",
                        "conclusion": "success",
                        "steps": [],
                    },
                ]
            }
        finally:
            self._exit()

    def text(self, route: str, **_kwargs: Any) -> str:
        self._enter(route)
        try:
            run_id = int(route.split("/")[2]) // 10
            self._sleep("log", run_id)
            return (
                '2026-11-24T12:00:01Z [factory-outcome-class] {"class":'
                f'"control_plane_failure","source":"nvidia","model":"m",'
                f'"target":"pr:{run_id}","kind":"review","selection":"s"}}\n'
            )
        finally:
            self._exit()


def _expected_order(hub: Hub) -> list[int]:
    failed = [run for run in hub.runs if run["conclusion"] == "failure"]
    return [run["id"] for run in sorted(failed, key=lambda r: r["updated_at"], reverse=True)]


def test_output_order_matches_sequential_under_staggered_completion() -> None:
    """Later candidates finishing first must not reorder the rows."""
    delays = {("jobs", run_id): (13 - run_id) * 0.03 for run_id in range(1, 13)}
    hub = Hub(delays=delays)
    found = failures.worker_failures(cast(GitHub, hub), START, runs=hub.runs)
    assert [row.run_id for row in found] == _expected_order(hub)
    assert [row.target for row in found] == [f"pr:{run_id}" for run_id in _expected_order(hub)]
    assert [row.error for row in found] == [f"error-{run_id}" for run_id in _expected_order(hub)]


def test_fetch_set_matches_the_sequential_read_failure() -> None:
    """Parallel reading performs exactly the sequential fetches, no more."""
    parallel_hub = Hub(count=4)
    parallel = failures.worker_failures(
        cast(GitHub, parallel_hub), START, runs=parallel_hub.runs
    )

    sequential_hub = Hub(count=4)
    tracker = Tracker(cast(GitHub, sequential_hub))
    sequential_runs = sorted(
        sequential_hub.runs, key=lambda r: r["updated_at"], reverse=True
    )
    sequential = [failures.read_failure(tracker, run) for run in sequential_runs]

    assert parallel == sequential
    assert sorted(parallel_hub.routes) == sorted(sequential_hub.routes)
    assert len(parallel_hub.routes) == 3 * 4


def test_one_candidates_failure_does_not_affect_the_others() -> None:
    """A jobs error drops only its row; an annotations error empties only its error."""
    hub = Hub(count=6, fail_jobs={3}, fail_annotations={5})
    found = failures.worker_failures(cast(GitHub, hub), START, runs=hub.runs)
    expected = [run_id for run_id in _expected_order(hub) if run_id != 3]
    assert [row.run_id for row in found] == expected
    by_id = {row.run_id: row for row in found}
    assert by_id[5].error == ""
    assert by_id[5].target == "pr:5"
    assert by_id[6].error == "error-6"


def test_worker_bound_is_respected_and_work_actually_overlaps() -> None:
    """Concurrent reads never exceed FAILURE_WORKERS, and do overlap."""
    delays = {("jobs", run_id): 0.25 for run_id in range(1, 13)}
    hub = Hub(delays=delays)
    found = failures.worker_failures(cast(GitHub, hub), START, runs=hub.runs)
    assert len(found) == 12
    assert hub.peak <= failures.FAILURE_WORKERS
    assert hub.peak >= 2


class CountingClient:
    """A GitHub stand-in whose clones carry their own call counters."""

    def __init__(self, hub: Hub) -> None:
        self.hub = hub
        self.calls = 0
        self.deadline: float | None = None

    def clone(self) -> CountingClient:
        return CountingClient(self.hub)

    def repo_api(self, route: str, **_kwargs: Any) -> Any:
        self.calls += 1
        return self.hub.repo_api(route)

    def text(self, route: str, **_kwargs: Any) -> str:
        self.calls += 1
        return self.hub.text(route)


def test_full_assembly_path_returns_every_candidate_row() -> None:
    """Regression: assembly must receive each candidate's run_id.

    A missing run_id argument once raised NameError inside assembly
    for every candidate; the per-candidate swallow around it dropped
    all rows silently. Two candidates through jobs+annotations+log
    must both come back, ordered, carrying their own ids.
    """
    hub = Hub(count=2)
    found = failures.worker_failures(cast(GitHub, hub), START, runs=hub.runs)
    assert [row.run_id for row in found] == [2, 1]
    assert [row.error for row in found] == ["error-2", "error-1"]
    assert [row.target for row in found] == ["pr:2", "pr:1"]
    assert [row.url for row in found] == [
        "https://github.com/acme/widgets/actions/runs/2",
        "https://github.com/acme/widgets/actions/runs/1",
    ]


def test_clone_call_counts_are_summed_back_onto_the_base_client() -> None:
    """Per-task clones must not hide fetches from the caller's accounting."""
    hub = Hub(count=4)
    client = CountingClient(hub)
    found = failures.worker_failures(cast(GitHub, client), START, runs=hub.runs)
    assert len(found) == 4
    assert client.calls == 3 * 4
