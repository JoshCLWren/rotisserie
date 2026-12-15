"""Bounded-concurrency coverage for doctor's parallel live checks.

`shared failures` per-PR reads (failing checks, then sync head reads) and
`worker rejections` per-scheduler-run follows run on the bounded
`parallel_reads` pool with per-task GitHub clones. These tests pin the
contract the sequential loops had: identical fetch set and output order,
earliest error surfaced in list order after the pool drains, clone call
counts summed onto the base client, and the caller's deadline propagated
into each clone.
"""

from __future__ import annotations

import json
import threading
import time
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from rotisserie.factory_console import runtime
from rotisserie.factory_console.github import GitHub, GitHubError, GitHubTimeoutError
from rotisserie.factory_console.service import baseline, doctor, outcomes, providers, queue
from rotisserie.factory_console.service.doctor_run import DEFAULT_WORKERS

REPO = "acme/widgets"
MAIN_FILE = "native/svc/src/shared.rs"
START = datetime(2026, 11, 24, tzinfo=UTC)
FMT_LOG = (
    f"Diff in /home/runner/work/w/w/{MAIN_FILE}:12:\n##[error]Process completed with exit code 1.\n"
)


class Hub:
    """Scripted `gh` transport: route delays, failure injection, live tracking."""

    def __init__(
        self,
        *,
        delays: dict[tuple[str, int], float] | None = None,
        fail_check_runs: set[int] | None = None,
    ) -> None:
        self.routes: list[str] = []
        self.lock = threading.Lock()
        self.live = 0
        self.peak = 0
        self.delays = delays or {}
        self.fail_check_runs = fail_check_runs or set()
        # PRs whose SECOND pulls/{n} read (only a sync-head fetch would
        # make one) fails: pinning that held PRs are never re-fetched.
        self.fail_second_pulls: set[int] = set()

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
        path = next(
            item
            for index, item in enumerate(args[1:], start=1)
            if not item.startswith("-") and args[index - 1] not in ("-f", "-F", "-X")
        ).removeprefix(f"repos/{REPO}/")
        self._enter(path)
        try:
            if "--allow-escape-sequences" in args:
                self._sleep("log", int(path.split("/")[2]) - 10)
                return FMT_LOG
            if path.startswith("pulls/") and path.endswith("/files"):
                return json.dumps([])
            if path.startswith("pulls/"):
                number = int(path.split("/")[1])
                self._sleep("pulls", number)
                if number in self.fail_second_pulls and self.routes.count(path) >= 2:
                    raise GitHubError(f"sync pulls boom for #{number}")
                return json.dumps({"head": {"sha": f"{number:040d}"}})
            if "/check-runs" in path:
                head = path.split("/")[1]
                number = int(head)
                self._sleep("check-runs", number)
                if number in self.fail_check_runs:
                    raise GitHubError(f"check-runs boom for #{number}")
                job = 10 + number
                return json.dumps(
                    {
                        "check_runs": [
                            {
                                "id": job,
                                "name": "rust-roll",
                                "conclusion": "failure",
                                "html_url": (
                                    f"https://github.com/{REPO}/actions/runs/70{number}/job/{job}"
                                ),
                                "completed_at": "2026-11-22T12:00:00Z",
                            }
                        ]
                    }
                )
            return json.dumps({})
        finally:
            self._exit()
            remaining = github._remaining()
            if remaining is not None and remaining <= 0:
                raise GitHubTimeoutError("timed out")


@pytest.fixture
def hub() -> Hub:
    return Hub()


def _pr(number: int, *, free: bool = True) -> SimpleNamespace:
    return SimpleNamespace(number=number, free=free, conflicted=False)


def _stub_analyze(monkeypatch: pytest.MonkeyPatch, report: baseline.Report) -> None:
    monkeypatch.setattr(baseline, "analyze", lambda _github, _red: report)


def test_red_fetches_overlap_bounded_with_counts_summed(
    monkeypatch: pytest.MonkeyPatch, hub: Hub
) -> None:
    prs = [_pr(number) for number in range(301, 309)]
    delays = {("pulls", number): 0.2 for number in range(301, 309)}
    hub.delays = delays
    monkeypatch.setattr(providers, "repository_variables", lambda _github: {})
    board = SimpleNamespace(prs=prs)
    monkeypatch.setattr(queue, "summarize_queue", lambda *_a, **_k: SimpleNamespace(board=board))
    monkeypatch.setattr(runtime, "completion_backlog", lambda rows: list(rows))
    monkeypatch.setattr(
        GitHub, "_run", lambda self, args, stdin=None, allow_exit_one=False: hub(self, list(args))
    )
    _stub_analyze(monkeypatch, baseline.Report())

    github = GitHub(REPO)
    finding = doctor.shared_failures(github, START)
    assert finding.status == "ok"
    # Per PR: pulls head + check-runs page + one failing log.
    pulls = [r for r in hub.routes if r.startswith("pulls/")]
    check_runs = [r for r in hub.routes if "/check-runs" in r]
    logs = [r for r in hub.routes if "/logs" in r]
    assert (len(pulls), len(check_runs), len(logs)) == (8, 8, 8)
    assert hub.peak <= DEFAULT_WORKERS
    assert hub.peak >= 2
    assert github.calls == len(hub.routes)


def test_sync_targets_keep_sorted_order_under_staggered_completion(
    monkeypatch: pytest.MonkeyPatch, hub: Hub
) -> None:
    prs = [_pr(301), _pr(302), _pr(303)]
    # Later PRs answer first; sync targets must still be sorted.
    hub.delays = {("pulls", 301): 0.3, ("pulls", 302): 0.05, ("pulls", 303): 0.15}
    monkeypatch.setattr(providers, "repository_variables", lambda _github: {})
    board = SimpleNamespace(prs=prs)
    monkeypatch.setattr(queue, "summarize_queue", lambda *_a, **_k: SimpleNamespace(board=board))
    monkeypatch.setattr(runtime, "completion_backlog", lambda rows: list(rows))
    monkeypatch.setattr(
        GitHub, "_run", lambda self, args, stdin=None, allow_exit_one=False: hub(self, list(args))
    )
    verdicts = tuple(
        baseline.Verdict(number, "rust-roll", baseline.FIXED_ON_MAIN, "fixed", "s", (), (), True)
        for number in (303, 301, 302)
    )
    _stub_analyze(monkeypatch, baseline.Report(verdicts=verdicts))

    finding = doctor.shared_failures(GitHub(REPO), START)
    assert (finding.status, finding.fix) == ("warn", "sync-main")
    assert finding.targets == (f"pr:301@{301:040d}", f"pr:302@{302:040d}", f"pr:303@{303:040d}")


def test_sync_head_fetch_covers_only_free_needs_sync_prs(
    monkeypatch: pytest.MonkeyPatch, hub: Hub
) -> None:
    """Held (non-free) PRs keep sequential semantics: never head-fetched.

    The sync loop reads pulls/{n} only for free needs-sync PRs, so a
    held PR is fetched exactly once overall (the red phase) and a
    hypothetical failure of a sync fetch for it cannot fail the check.
    """
    prs = [_pr(301), _pr(302), _pr(304, free=False)]
    hub.fail_second_pulls = {304}
    monkeypatch.setattr(providers, "repository_variables", lambda _github: {})
    board = SimpleNamespace(prs=prs)
    monkeypatch.setattr(queue, "summarize_queue", lambda *_a, **_k: SimpleNamespace(board=board))
    monkeypatch.setattr(runtime, "completion_backlog", lambda rows: list(rows))
    monkeypatch.setattr(
        GitHub, "_run", lambda self, args, stdin=None, allow_exit_one=False: hub(self, list(args))
    )
    verdicts = tuple(
        baseline.Verdict(number, "rust-roll", baseline.FIXED_ON_MAIN, "fixed", "s", (), (), True)
        for number in (301, 302, 304)
    )
    _stub_analyze(monkeypatch, baseline.Report(verdicts=verdicts))

    finding = doctor.shared_failures(GitHub(REPO), START)
    assert (finding.status, finding.fix) == ("warn", "sync-main")
    assert finding.targets == (f"pr:301@{301:040d}", f"pr:302@{302:040d}")
    assert "#304 also need it once their workers finish" in finding.text
    # Red phase reads every PR's head once; the sync phase re-reads
    # only the free needs-sync PRs — never the held #304.
    assert hub.routes.count("pulls/304") == 1
    assert hub.routes.count("pulls/301") == 2
    assert hub.routes.count("pulls/302") == 2


def test_earliest_pr_error_surfaces_after_every_fetch_drains(
    monkeypatch: pytest.MonkeyPatch, hub: Hub
) -> None:
    prs = [_pr(301), _pr(302), _pr(303)]
    hub.fail_check_runs = {302}
    hub.delays = {("pulls", 303): 0.05}
    monkeypatch.setattr(providers, "repository_variables", lambda _github: {})
    board = SimpleNamespace(prs=prs)
    monkeypatch.setattr(queue, "summarize_queue", lambda *_a, **_k: SimpleNamespace(board=board))
    monkeypatch.setattr(runtime, "completion_backlog", lambda rows: list(rows))
    monkeypatch.setattr(
        GitHub, "_run", lambda self, args, stdin=None, allow_exit_one=False: hub(self, list(args))
    )
    _stub_analyze(monkeypatch, baseline.Report())

    github = GitHub(REPO)
    with pytest.raises(GitHubError, match="check-runs boom for #302"):
        doctor.shared_failures(github, START)
    # The pool drained: PR #303's fetches happened despite #302 failing.
    assert any(route == "pulls/303" for route in hub.routes)
    assert github.calls == len(hub.routes)


def test_parent_deadline_is_propagated_into_clone_budgets(
    monkeypatch: pytest.MonkeyPatch, hub: Hub
) -> None:
    prs = [_pr(301), _pr(302)]
    hub.delays = {("pulls", 301): 0.3, ("pulls", 302): 0.3}
    monkeypatch.setattr(providers, "repository_variables", lambda _github: {})
    board = SimpleNamespace(prs=prs)
    monkeypatch.setattr(queue, "summarize_queue", lambda *_a, **_k: SimpleNamespace(board=board))
    monkeypatch.setattr(runtime, "completion_backlog", lambda rows: list(rows))
    monkeypatch.setattr(
        GitHub, "_run", lambda self, args, stdin=None, allow_exit_one=False: hub(self, list(args))
    )
    _stub_analyze(monkeypatch, baseline.Report())

    github = GitHub(REPO)
    with github.bounded(0.05), pytest.raises(GitHubTimeoutError):
        doctor.shared_failures(github, START)


class OutcomesHub:
    """Scripted transport for `request_outcomes` routine scheduler runs.

    Each routine run has one dispatch job whose log names one assignment;
    no worker run exists for it, so the PR read and judge decide the row.
    """

    def __init__(self) -> None:
        self.routes: list[str] = []
        self.lock = threading.Lock()
        self.live = 0
        self.peak = 0
        self.delays: dict[tuple[str, int], float] = {}
        self.fail_jobs_github: set[int] = set()
        self.fail_jobs_value: set[int] = set()
        self.starts: dict[int, str] = {}

    def _enter(self, route: str) -> None:
        with self.lock:
            self.routes.append(route)
            self.live += 1
            self.peak = max(self.peak, self.live)

    def _exit(self) -> None:
        with self.lock:
            self.live -= 1

    def __call__(self, github: GitHub, args: list[str]) -> str:
        remaining = github._remaining()
        if remaining is not None and remaining <= 0:
            raise GitHubTimeoutError("timed out")
        github.calls += 1
        path = next(
            item
            for index, item in enumerate(args[1:], start=1)
            if not item.startswith("-") and args[index - 1] not in ("-f", "-F", "-X")
        ).removeprefix(f"repos/{REPO}/")
        self._enter(path)
        try:
            if path.startswith("actions/workflows/fixed-model-factory-dispatch.yml/runs"):
                runs = [
                    {
                        "id": run_id,
                        "status": "completed",
                        "conclusion": "success",
                        "display_title": "Factory dispatch · roster pass",
                        "created_at": self.starts[run_id],
                    }
                    for run_id in sorted(self.starts)
                ]
                return json.dumps({"workflow_runs": runs})
            if path.startswith("actions/workflows/free-model-factory-entry.yml/runs"):
                time.sleep(self.delays.get(("worker-runs", 0), 0.0))
                return json.dumps({"workflow_runs": []})
            if path.startswith("actions/runs/") and path.endswith("/jobs?per_page=100"):
                run_id = int(path.split("/")[2])
                time.sleep(self.delays.get(("jobs", run_id), 0.01))
                if run_id in self.fail_jobs_github:
                    raise GitHubError(f"jobs boom for run {run_id}")
                if run_id in self.fail_jobs_value:
                    raise ValueError(f"bad json for run {run_id}")
                return json.dumps({"jobs": [{"name": "dispatch", "id": 9000 + run_id}]})
            if path.startswith("actions/jobs/") and path.endswith("/logs"):
                job_id = int(path.split("/")[2])
                run_id = job_id - 9000
                assignment = {
                    "kind": "pr",
                    "number": 500 + run_id,
                    "stage": "factory:review",
                    "action": "review",
                }
                return f"Factory 7 assignment: {json.dumps(assignment)}\n"
            if path.startswith("pulls/"):
                return json.dumps(
                    {
                        "state": "open",
                        "merged": False,
                        "mergeable": True,
                        "mergeable_state": "clean",
                        "labels": [],
                    }
                )
            return json.dumps({})
        finally:
            self._exit()
            remaining = github._remaining()
            if remaining is not None and remaining <= 0:
                raise GitHubTimeoutError("timed out")


@pytest.fixture
def outcomes_hub(monkeypatch: pytest.MonkeyPatch) -> OutcomesHub:
    hub = OutcomesHub()
    monkeypatch.setattr(
        GitHub, "_run", lambda self, args, stdin=None, allow_exit_one=False: hub(self, list(args))
    )
    return hub


def _routine_starts(run_ids: list[int]) -> dict[int, str]:
    return {run_id: f"2026-12-15T{offset:02d}:00:00Z" for offset, run_id in enumerate(run_ids)}


def test_worker_rejections_outcomes_overlap_bounded_ordered_counted(
    outcomes_hub: OutcomesHub,
) -> None:
    run_ids = list(range(101, 109))
    outcomes_hub.starts = _routine_starts(run_ids)
    outcomes_hub.delays = {("jobs", run_id): 0.15 for run_id in run_ids}

    github = GitHub(REPO)
    found = outcomes.request_outcomes(github, since=START, targeted_only=False)
    # Newest first, exactly the sequential order regardless of completion.
    assert [item.target for item in found] == [f"pr:{500 + run_id}" for run_id in reversed(run_ids)]
    assert all(item.goal == "met" for item in found)
    assert 2 <= outcomes_hub.peak <= DEFAULT_WORKERS
    assert github.calls == len(outcomes_hub.routes)
    for run_id in run_ids:
        assert outcomes_hub.routes.count(f"actions/runs/{run_id}/jobs?per_page=100") == 1
        assert outcomes_hub.routes.count(f"actions/jobs/{9000 + run_id}/logs") == 1


def test_worker_rejections_earliest_github_error_beats_later_value_error(
    outcomes_hub: OutcomesHub,
) -> None:
    run_ids = [201, 202, 203]
    outcomes_hub.starts = _routine_starts(run_ids)
    outcomes_hub.fail_jobs_github = {202}
    outcomes_hub.fail_jobs_value = {203}

    github = GitHub(REPO)
    with pytest.raises(GitHubError, match="jobs boom for run 202"):
        outcomes.request_outcomes(github, since=START, targeted_only=False)
    # The pool drained (run 203 was still fetched) and counters summed back.
    assert "actions/runs/203/jobs?per_page=100" in outcomes_hub.routes
    assert github.calls == len(outcomes_hub.routes)


def test_worker_rejections_earliest_value_error_beats_later_github_error(
    outcomes_hub: OutcomesHub,
) -> None:
    run_ids = [201, 202, 203]
    outcomes_hub.starts = _routine_starts(run_ids)
    outcomes_hub.fail_jobs_value = {202}
    outcomes_hub.fail_jobs_github = {203}

    github = GitHub(REPO)
    with pytest.raises(ValueError, match="bad json for run 202"):
        outcomes.request_outcomes(github, since=START, targeted_only=False)
    assert "actions/runs/203/jobs?per_page=100" in outcomes_hub.routes
    assert github.calls == len(outcomes_hub.routes)


def test_worker_rejections_identical_reads_coalesce_across_clones(
    outcomes_hub: OutcomesHub,
) -> None:
    # Same dispatch instant and worker for both assignments: the
    # find_worker_run list read is byte-identical, so the shared memo
    # must answer both clones with one transport fetch.
    outcomes_hub.starts = {301: "2026-12-15T01:00:00Z", 302: "2026-12-15T01:00:00Z"}
    outcomes_hub.delays = {("worker-runs", 0): 0.25, ("jobs", 301): 0.01, ("jobs", 302): 0.01}

    github = GitHub(REPO)
    github.cached_reads = True
    found = outcomes.request_outcomes(github, since=START, targeted_only=False)
    assert len(found) == 2
    worker_run_reads = [
        route for route in outcomes_hub.routes if route.startswith("actions/workflows/free-model")
    ]
    assert len(worker_run_reads) == 1
