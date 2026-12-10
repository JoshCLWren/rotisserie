"""A just-created run can answer 404 for its jobs before GitHub lists them."""

from __future__ import annotations

from typing import Any

import pytest

from rotisserie.factory_console.github import GitHub, GitHubNotFoundError
from rotisserie.factory_console.tracker import Clock, Tracker


class Flaky(GitHub):
    def __init__(self, misses: int) -> None:
        super().__init__("owner/repo", executable="sh")
        self.misses = misses
        self.calls = 0

    def repo_api(self, path: str, **_: Any) -> Any:
        self.calls += 1
        if self.calls <= self.misses:
            raise GitHubNotFoundError("GitHub says that does not exist or you cannot see it.")
        return {"jobs": [{"id": 1, "name": "rotisserie / dispatch"}]}


def tracker(github: GitHub, slept: list[float]) -> Tracker:
    return Tracker(github, Clock(sleep=slept.append))


def test_jobs_waits_out_a_fresh_run_404() -> None:
    slept: list[float] = []
    github = Flaky(misses=2)
    assert [job["id"] for job in tracker(github, slept).jobs(5)] == [1]
    assert github.calls == 3 and slept == [2.0, 4.0]


def test_jobs_still_raises_when_the_run_never_appears() -> None:
    slept: list[float] = []
    with pytest.raises(GitHubNotFoundError):
        tracker(Flaky(misses=10), slept).jobs(5)
    assert slept == [2.0, 4.0]


def test_a_finished_run_version_reads_once() -> None:
    github = Flaky(misses=1)
    with pytest.raises(GitHubNotFoundError):
        tracker(github, []).jobs(5, version="1:2026-12-10T00:00:00Z")
    assert github.calls == 1
