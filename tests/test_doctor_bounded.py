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

    def slow() -> JSON:
        time.sleep(0.6)
        return {"sha": "a" * 40}

    fake.routes[r"commits/HEAD$"] = slow
    _, out = invoke(["doctor"])
    assert "timed out; not checked" in out
