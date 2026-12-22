"""One invocation, one fetch per identical read: the call-dedupe contract.

``baste doctor`` used to fetch the repository variables four times and the
open issue/PR lists three times each in a single run. These tests count the
underlying ``gh`` calls (the transport) rather than the answers, so a
second identical read must not reach it again.
"""

from __future__ import annotations

import copy
import json
import threading
import time
from collections import Counter
from collections.abc import Callable, Sequence
from typing import Any, cast

import pytest
from test_factory_console import FakeGitHub, fake, invoke  # type: ignore[import-not-found]

from rotisserie.factory_console.github import GitHub, GitHubTimeoutError
from rotisserie.factory_console.read_cache import ReadCache
from rotisserie.factory_console.service import baseline, checks, providers

__all__ = ["fake"]

REPO = "acme/widgets"
HEAD = "a" * 40


class Counting:
    """A ``_run`` replacement recording every argv it is asked to execute."""

    def __init__(self, handler: Callable[[list[str]], str]) -> None:
        self.handler = handler
        self.calls: list[list[str]] = []

    def __call__(self, args: Sequence[str]) -> str:
        argv = list(args)
        self.calls.append(argv)
        return self.handler(argv)

    def count(self, needle: str) -> int:
        return sum(1 for call in self.calls if needle in " ".join(call))


def install(monkeypatch: pytest.MonkeyPatch, transport: Counting) -> None:
    monkeypatch.setattr(
        GitHub,
        "_run",
        lambda self, args, stdin=None, allow_exit_one=False: transport(args),
    )


def cached_github(tmp_path: Any, *, reads: bool = True) -> GitHub:
    github = GitHub(REPO)
    github.use_cache(ReadCache(tmp_path / "reads", max_age=60), reads=reads)
    return github


def test_identical_reads_within_one_invocation_fetch_once(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    transport = Counting(lambda argv: json.dumps({"n": len(transport.calls)}))
    install(monkeypatch, transport)
    github = cached_github(tmp_path)
    assert github.repo_api("issues") == github.repo_api("issues") == {"n": 1}
    assert transport.count("issues") == 1
    github.repo_api("issues/2")
    assert len(transport.calls) == 2


def test_repository_variables_fetch_once_for_repeat_callers(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    transport = Counting(lambda argv: '[{"name": "X_LIMIT", "value": "7"}]')
    install(monkeypatch, transport)
    github = cached_github(tmp_path)
    first = providers.repository_variables(github)
    second = providers.repository_variables(github)
    assert first == second and first["X_LIMIT"] == "7"
    assert transport.count("variable list") == 1


def test_a_write_clears_the_memo_and_ends_cached_reads(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    transport = Counting(lambda argv: json.dumps({"n": len(transport.calls)}))
    install(monkeypatch, transport)
    github = cached_github(tmp_path)
    assert github.repo_api("issues") == {"n": 1}
    assert github.repo_api("issues") == {"n": 1}
    github.repo_api("issues/1/labels", method="POST", fields={"labels[]": "y"})
    # After its own write the client no longer serves cached reads at all.
    assert github.repo_api("issues") == {"n": 3}
    assert github.repo_api("issues") == {"n": 4}
    assert transport.count("issues") == 4


def test_another_clients_write_orphans_the_memo(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    transport = Counting(lambda argv: json.dumps({"n": len(transport.calls)}))
    install(monkeypatch, transport)
    folder = tmp_path / "reads"
    reader = GitHub(REPO)
    reader.use_cache(ReadCache(folder, max_age=60), reads=True)
    writer = GitHub(REPO)
    writer.use_cache(ReadCache(folder, max_age=60), reads=True)
    assert reader.repo_api("issues") == {"n": 1}
    assert reader.repo_api("issues") == {"n": 1}  # memoized, no new call
    writer.gh("issue", "edit", "1", "--add-label", "x")  # bumps the generation
    assert reader.repo_api("issues") == {"n": 3}  # orphaned memo refetches
    assert reader.repo_api("issues") == {"n": 3}
    assert len(transport.calls) == 3


def test_a_client_that_may_not_serve_cached_reads_rereads(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Polling commands (watch --follow, follow) run with reads off; their
    # re-reads must stay live, so the memo stays out of their way.
    transport = Counting(lambda argv: json.dumps({"n": len(transport.calls)}))
    install(monkeypatch, transport)
    github = cached_github(tmp_path, reads=False)
    assert github.repo_api("issues") == {"n": 1}
    assert github.repo_api("issues") == {"n": 2}


def test_concurrent_clones_coalesce_onto_one_fetch(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    def slow(argv: list[str]) -> str:
        time.sleep(0.3)
        return json.dumps({"n": len(transport.calls)})

    transport = Counting(slow)
    install(monkeypatch, transport)
    github = cached_github(tmp_path)
    clones = [copy.copy(github) for _ in range(4)]  # doctor's per-check clones
    results: list[object] = []
    threads = [
        threading.Thread(target=lambda c=clone: results.append(c.repo_api("issues")))
        for clone in clones
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results == [{"n": 1}] * 4
    assert len(transport.calls) == 1


def test_a_waiting_caller_respects_its_own_deadline(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = threading.Event()

    def slow(argv: list[str]) -> str:
        started.set()
        time.sleep(0.6)
        return "{}"

    transport = Counting(slow)
    install(monkeypatch, transport)
    github = cached_github(tmp_path)
    fetcher = threading.Thread(target=lambda: github.repo_api("issues"))
    fetcher.start()
    assert started.wait(5)
    waiter = copy.copy(github)
    with waiter.bounded(0.05), pytest.raises(GitHubTimeoutError):
        waiter.repo_api("issues")
    fetcher.join()
    assert len(transport.calls) == 1


def test_doctor_fetches_each_shared_read_once(fake: FakeGitHub) -> None:
    invoke(["doctor"])
    assert sum(1 for c in fake.calls if c[:2] == ["variable", "list"]) == 1
    assert sum(1 for c in fake.calls if c[:2] == ["issue", "list"]) == 1
    assert sum(1 for c in fake.calls if c[:2] == ["pr", "list"]) == 1
    assert sum(1 for c in fake.calls if "commits/HEAD" in " ".join(c)) == 1


class CheckRuns:
    """Scripted transport for one head's check runs, counting every read."""

    def __init__(self, runs: list[dict[str, object]]) -> None:
        self.runs = runs
        self.check_runs_reads = 0
        self.log_reads: list[str] = []

    def __call__(self, args: Sequence[str]) -> str:
        argv = list(args)
        if "--allow-escape-sequences" in argv:
            path = next(item for item in argv if item.startswith("repos/"))
            self.log_reads.append(path.rsplit("/", 2)[-2])
            return "Diff in /home/runner/work/w/w/src/a.rs:1:\n"
        path = next(item for item in argv[1:] if item.startswith("repos/"))
        assert f"commits/{HEAD}/check-runs" in path, argv
        self.check_runs_reads += 1
        return json.dumps({"check_runs": self.runs})


def test_checks_reads_the_head_once_and_logs_only_failures(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    transport = CheckRuns(
        [
            {
                "id": 71,
                "name": "rust",
                "status": "completed",
                "conclusion": "failure",
                "html_url": "u1",
                "completed_at": "2026-01-01T00:00:00Z",
            },
            {
                "id": 72,
                "name": "lint",
                "status": "completed",
                "conclusion": "success",
                "html_url": "u2",
            },
            {"id": 73, "name": "ci", "status": "queued", "conclusion": None, "html_url": "u3"},
        ]
    )
    install(monkeypatch, Counting(transport.__call__))
    github = cached_github(tmp_path)
    failing = checks.failing_checks_at(github, HEAD)
    pending = checks.pending_checks_at(github, HEAD)
    assert [item.name for item in failing] == ["rust"]
    assert [item.name for item in pending] == ["ci"]
    assert transport.check_runs_reads == 1  # failing + pending share one read
    assert transport.log_reads == ["71"]  # only the failing job's log


def test_checks_downloads_no_logs_when_nothing_failed(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    transport = CheckRuns(
        [
            {
                "id": 72,
                "name": "lint",
                "status": "completed",
                "conclusion": "success",
                "html_url": "u2",
            },
        ]
    )
    install(monkeypatch, Counting(transport.__call__))
    github = cached_github(tmp_path)
    assert checks.failing_checks_at(github, HEAD) == []
    assert checks.pending_checks_at(github, HEAD) == []
    assert transport.check_runs_reads == 1
    assert transport.log_reads == []


class MainRuns:
    """Stub GitHub for the inheritance pass; counts each endpoint family."""

    repo = REPO

    def __init__(self) -> None:
        self.calls: Counter[str] = Counter()

    def api(self, path: str) -> Any:
        self.calls["repo"] += 1
        return {"default_branch": "main"}

    def repo_api(self, route: str) -> Any:
        if route == "actions/runs/55":
            self.calls["run"] += 1
            return {"workflow_id": 55}
        if route.startswith("actions/workflows/55/runs"):
            self.calls["branch_runs"] += 1
            return {
                "workflow_runs": [
                    {
                        "id": 99,
                        "event": "push",
                        "head_sha": "b" * 40,
                        "html_url": "ru",
                        "updated_at": "2026-01-02T00:00:00Z",
                    }
                ]
            }
        if route.startswith("actions/runs/99/jobs"):
            self.calls["jobs"] += 1
            return {
                "jobs": [
                    {
                        "id": 1,
                        "name": "Frontend",
                        "conclusion": "success",
                        "html_url": "j1",
                        "completed_at": "2026-01-02T00:00:00Z",
                    },
                    {
                        "id": 2,
                        "name": "Backend",
                        "conclusion": "success",
                        "html_url": "j2",
                        "completed_at": "2026-01-02T00:00:00Z",
                    },
                ]
            }
        raise AssertionError(route)

    def text(self, path: str) -> str:
        raise AssertionError(f"unexpected log read: {path}")


def failing(name: str, job: int) -> checks.FailingCheck:
    return checks.FailingCheck(
        name,
        f"https://github.com/{REPO}/actions/runs/55/job/{job}",
        "other",
        "summary",
        (),
        "2026-01-01T00:00:00Z",
    )


def test_main_inheritance_reads_each_run_endpoint_once_per_report() -> None:
    stub = MainRuns()
    reader = baseline.Reader(cast(GitHub, stub))
    frontend = reader.main_check(failing("Frontend", 1))
    backend = reader.main_check(failing("Backend", 2))
    assert frontend is not None and frontend.name == "Frontend"
    assert backend is not None and backend.name == "Backend"
    # Same run, same workflow, same candidate run: one read each, not per name.
    assert dict(stub.calls) == {"repo": 1, "run": 1, "branch_runs": 1, "jobs": 1}


def test_a_second_thread_never_reads_a_half_made_credential_fingerprint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ``None`` fingerprint misses every cached entry, so panels fetched twice."""
    github = GitHub(REPO, env={})
    seen: list[str | None] = []
    calls = 0

    def secret(env: object) -> str:
        nonlocal calls
        calls += 1
        if calls == 1:  # another caller arrives while the first is still hashing
            seen.append(github._auth_fingerprint())
        return "token"

    monkeypatch.setattr("rotisserie.factory_console.github.hosts_secret", secret)
    assert github._auth_fingerprint() is not None
    assert seen == [github._auth_fingerprint()]
