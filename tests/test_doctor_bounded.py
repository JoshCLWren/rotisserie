"""``baste doctor`` always answers: every check runs under a time budget."""

from __future__ import annotations

import time
from collections.abc import Sequence

import pytest
from test_factory_console import FakeGitHub, fake, invoke  # type: ignore[import-not-found]

from rotisserie.factory_console.github import JSON, GitHub, GitHubTimeoutError
from rotisserie.factory_console.service import doctor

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
