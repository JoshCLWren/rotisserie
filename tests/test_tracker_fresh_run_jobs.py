"""A just-created run can answer 404 for its jobs before GitHub lists them."""

from __future__ import annotations

from typing import Any

import pytest

from rotisserie.factory_console.github import GitHub, GitHubNotFoundError
from rotisserie.factory_console.tracker import (
    SUBMITTED_RUN_ATTEMPTS,
    SUBMITTED_RUN_PAUSE,
    Clock,
    Tracker,
)


class Flaky(GitHub):
    def __init__(self, misses: int) -> None:
        super().__init__("owner/repo", executable="sh")
        self.misses = misses
        self.calls = 0

    def repo_api(self, path: str, **_: Any) -> Any:
        self.calls += 1
        if self.calls <= self.misses:
            raise GitHubNotFoundError("missing")
        return {"jobs": [{"id": 1, "name": "rotisserie / dispatch"}]}


def tracker(github: GitHub, slept: list[float]) -> Tracker:
    return Tracker(github, Clock(sleep=slept.append))


def test_fresh_run_waits_out_a_404() -> None:
    slept: list[float] = []
    github = Flaky(misses=2)
    assert [job["id"] for job in tracker(github, slept).jobs(5, fresh=True)] == [1]
    assert github.calls == 3 and slept == [SUBMITTED_RUN_PAUSE] * 2


def test_fresh_run_gives_up_when_it_never_appears() -> None:
    slept: list[float] = []
    github = Flaky(misses=10**6)
    with pytest.raises(GitHubNotFoundError):
        tracker(github, slept).jobs(5, fresh=True)
    assert github.calls == SUBMITTED_RUN_ATTEMPTS
    assert len(slept) == SUBMITTED_RUN_ATTEMPTS - 1


def test_ordinary_caller_on_an_old_run_fails_at_once() -> None:
    slept: list[float] = []
    github = Flaky(misses=10)
    with pytest.raises(GitHubNotFoundError):
        tracker(github, slept).jobs(5)
    assert github.calls == 1 and slept == []


def test_a_finished_run_version_reads_once() -> None:
    github = Flaky(misses=1)
    with pytest.raises(GitHubNotFoundError):
        tracker(github, []).jobs(5, version="1:2026-12-10T00:00:00Z", fresh=True)
    assert github.calls == 1
