"""Bounded-concurrency coverage for doctor's `shared failures` check.

The per-PR reads (failing checks, then sync head reads) run on the
bounded `parallel_reads` pool with per-task GitHub clones. These tests
pin the contract the sequential loops had: identical fetch set and
output order, earliest GitHubError surfaced in list order after the
pool drains, clone call counts summed onto the base client, and the
caller's deadline propagated into each clone.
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
from rotisserie.factory_console.service import baseline, doctor, providers, queue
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
