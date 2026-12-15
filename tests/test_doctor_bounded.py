"""``baste doctor`` always answers: every check runs under a time budget."""

from __future__ import annotations

import time
from collections.abc import Sequence
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import cast

import pytest
from test_factory_console import FakeGitHub, fake, invoke  # type: ignore[import-not-found]

from rotisserie.factory_console import runtime
from rotisserie.factory_console.github import (
    JSON,
    GitHub,
    GitHubRateLimitError,
    GitHubTimeoutError,
)
from rotisserie.factory_console.service import baseline, checks, doctor, providers, queue

__all__ = ["fake"]


class SlowGitHub(GitHub):
    """Answers every call, but only after more time than a test budget allows."""

    def _run(
        self, args: Sequence[str], *, stdin: str | None = None, allow_exit_one: bool = False
    ) -> str:
        time.sleep(0.05)
        return "{}"


def test_a_bounded_block_stops_starting_calls_after_its_deadline() -> None:
    github = SlowGitHub("acme/widgets")
    with github.bounded(0.02):
        github.repo_api("first")
        with pytest.raises(GitHubTimeoutError):
            github.repo_api("second")
    assert github.deadline is None


def test_a_bounded_call_kills_a_hanging_subprocess() -> None:
    github = GitHub("acme/widgets", executable="sh", timeout=30)
    started = time.monotonic()
    with github.bounded(0.2), pytest.raises(GitHubTimeoutError):
        github._run(["-c", "sleep 10"])
    assert time.monotonic() - started < 5


def test_doctor_reports_a_slow_check_as_timed_out(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(doctor, "CHECK_TIMEOUT", 0.3)
    monkeypatch.setattr(doctor, "DOCTOR_TIMEOUT", 5.0)

    # A read no earlier check in this run has memoized: the worker-runs list
    # is slow, so the jobs read it triggers starts past the check's budget.
    # (The shared commits/HEAD read cannot play this role any more: the
    # per-invocation memo legitimately answers later checks from it.)
    def slow_runs() -> JSON:
        time.sleep(0.6)
        return {
            "workflow_runs": [
                {
                    "id": 42,
                    "conclusion": "failure",
                    "updated_at": "2026-11-21T22:30:00Z",
                }
            ]
        }

    fake.routes[r"free-model-factory-entry\.yml/runs\?status=completed"] = slow_runs
    fake.routes[r"actions/runs/42/jobs"] = {"jobs": []}
    _, out = invoke(["doctor"])
    assert "model availability" in out and "timed out; not checked" in out
    assert "scheduler:" in out  # siblings still report


def test_a_clone_has_its_own_deadline() -> None:
    github = SlowGitHub("acme/widgets")
    clone = github.clone()
    with github.bounded(0.02):
        github.repo_api("first")
        with pytest.raises(GitHubTimeoutError):
            github.repo_api("second")
    assert clone.deadline is None
    clone.repo_api("first")  # the exhausted parent deadline does not leak in


def test_a_slow_check_times_out_alone_and_its_siblings_still_report(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One slow read must not starve the checks after it, as the shared 25s
    deadline did to model availability, shared failures and review deadlocks."""
    monkeypatch.setattr(doctor, "CHECK_TIMEOUT", 0.3)
    monkeypatch.setattr(doctor, "DOCTOR_TIMEOUT", 5.0)

    def slow() -> JSON:
        time.sleep(0.6)
        return {"sha": "a" * 40}

    fake.routes[r"commits/HEAD$"] = slow
    started = time.monotonic()
    _, out = invoke(["doctor"])
    elapsed = time.monotonic() - started
    assert "main verification: timed out; not checked" in out
    for sibling in (
        "worker rejections",
        "model availability",
        "shared failures",
        "review deadlocks",
    ):
        assert f"{sibling}:" in out
    assert "checks skipped" not in out
    assert elapsed < doctor.DOCTOR_TIMEOUT


def test_a_rate_limit_in_the_concurrent_checks_reports_one_api_row(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    def blocked() -> JSON:
        raise GitHubRateLimitError("GitHub's API rate limit is exhausted.")

    fake.routes[r"fixed-model-factory-dispatch\.yml/runs"] = blocked
    code, out = invoke(["doctor"])
    assert code == 4
    assert out.count("GitHub API:") == 1
    assert "model availability:" in out


def test_shared_failures_reuses_the_board_head_sha(monkeypatch: pytest.MonkeyPatch) -> None:
    """The board already fetched each PR's head; no pulls/{n} re-reads.

    Pins both reuse sites in ``shared_failures``: the per-PR failing-checks
    read goes through the board's ``headRefOid``, and the sync loop's head
    comes from the same map — a `pulls/{n}` fetch would show up here.
    """
    head = "a" * 40
    board_row = {"number": 7, "title": "Seven", "headRefOid": head}
    monkeypatch.setattr(providers, "repository_variables", lambda github: {})
    monkeypatch.setattr(
        queue,
        "summarize_queue",
        lambda github, now, variables: SimpleNamespace(board=SimpleNamespace(prs=[board_row])),
    )
    monkeypatch.setattr(
        runtime,
        "completion_backlog",
        lambda prs: [SimpleNamespace(number=7, free=True, conflicted=False)],
    )
    seen: dict[str, object] = {}

    def failing_at(github: object, at: str) -> list[checks.FailingCheck]:
        seen["head"] = at
        return [checks.FailingCheck("tests", "https://example.test/job/1", "tests", "boom")]

    def failing_by_number(github: object, number: int) -> list[checks.FailingCheck]:
        raise AssertionError(f"failing_checks re-read pulls/{number} head")

    monkeypatch.setattr(checks, "failing_checks_at", failing_at)
    monkeypatch.setattr(checks, "failing_checks", failing_by_number)
    monkeypatch.setattr(
        baseline,
        "analyze",
        lambda github, red: SimpleNamespace(incidents=[], needs_sync=lambda number: True),
    )

    class StubGitHub:
        calls = 0

        def _remaining(self) -> None:
            return None

        def clone(self) -> StubGitHub:
            return self

        def repo_api(self, route: str) -> object:
            raise AssertionError(f"unexpected repo_api read: {route}")

    finding = doctor.shared_failures(cast(GitHub, StubGitHub()), datetime.now(UTC))

    assert seen["head"] == head
    assert finding.targets == (f"pr:7@{head}",)
