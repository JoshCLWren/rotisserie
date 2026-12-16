"""``baste ci-stats`` per-job queue waits: started_at minus created_at.

Pins that each timed job occurrence contributes its queue wait (never
its duration) to a per-name median, that occurrences missing either
timestamp are excluded honestly (``queue_wait_n`` counts contributors,
median is None when none contribute), that the median composes with the
#627 event/branch-filtered sample, and that the #628 top-8 text cut and
existing JSON fields are unchanged beside the additive queue fields.
Zero added API calls: waits come from the already-fetched jobs payload
(``parse_job`` previously dropped ``created_at``).
"""

from __future__ import annotations

import io
import json
import re
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest

from rotisserie import cli
from rotisserie.factory_console import commands
from rotisserie.factory_console.github import GitHub, GitHubNotFoundError
from rotisserie.factory_console.service import ci_job_stats, ci_stats

BASE = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
FMT = "%Y-%m-%dT%H:%M:%SZ"


def stamp(minutes_before_base: int) -> str:
    """ISO timestamp ``minutes_before_base`` minutes before BASE."""
    return (BASE - timedelta(minutes=minutes_before_base)).strftime(FMT)


def timed_job(
    name: str, *, seconds: float = 100.0, queue_wait: float | None = None
) -> ci_stats.CiJob:
    """One timed job row for direct aggregation units."""
    return ci_stats.CiJob(
        id=1,
        name=name,
        started_at="",
        duration_seconds=seconds,
        needs=(),
        queue_wait_seconds=queue_wait,
    )


def test_parse_job_carries_queue_wait_from_fetched_payload() -> None:
    """created_at/started_at in the jobs payload price the queue wait."""
    job = ci_stats.parse_job(
        {
            "id": 7,
            "name": "build",
            "created_at": stamp(30),
            "started_at": stamp(28),
            "completed_at": stamp(23),
        }
    )
    assert job.queue_wait_seconds == 120.0
    assert job.duration_seconds == 300.0


def test_parse_job_queue_wait_zero_and_missing_timestamps() -> None:
    """Same-second starts wait 0; missing created/started stays None."""
    same_second = ci_stats.parse_job(
        {
            "id": 7,
            "name": "build",
            "created_at": stamp(30),
            "started_at": stamp(30),
            "completed_at": stamp(25),
        }
    )
    assert same_second.queue_wait_seconds == 0.0

    never_started = ci_stats.parse_job(
        {
            "id": 8,
            "name": "queued-forever",
            "created_at": stamp(30),
            "started_at": None,
            "completed_at": None,
        }
    )
    assert never_started.queue_wait_seconds is None
    assert never_started.duration_seconds is None

    no_created = ci_stats.parse_job(
        {"id": 9, "name": "legacy", "started_at": stamp(28), "completed_at": stamp(23)}
    )
    assert no_created.queue_wait_seconds is None
    assert no_created.duration_seconds == 300.0


def test_queue_wait_median_odd_even_and_multi_instance() -> None:
    """Medians follow occurrence waits; repeated names contribute each wait."""
    odd = ci_job_stats.build_job_stats(
        [
            (1, (timed_job("build", queue_wait=60.0),)),
            (2, (timed_job("build", queue_wait=180.0),)),
            (3, (timed_job("build", queue_wait=300.0),)),
        ],
        decomposed=3,
    )
    assert odd[0].queue_wait_median_seconds == 180.0
    assert odd[0].queue_wait_n == 3

    even = ci_job_stats.build_job_stats(
        [
            (1, (timed_job("build", queue_wait=60.0),)),
            (2, (timed_job("build", queue_wait=180.0),)),
        ],
        decomposed=2,
    )
    assert even[0].queue_wait_median_seconds == 120.0
    assert even[0].queue_wait_n == 2

    duplicated = ci_job_stats.build_job_stats(
        [
            (1, (timed_job("x", queue_wait=10.0), timed_job("x", queue_wait=30.0))),
            (2, (timed_job("x", queue_wait=50.0),)),
        ],
        decomposed=2,
    )
    assert duplicated[0].queue_wait_median_seconds == 30.0
    assert duplicated[0].queue_wait_n == 3
    assert duplicated[0].runs == 2


def test_queue_wait_exclusions_are_counted_honestly() -> None:
    """Timed occurrences without both timestamps do not enter the median."""
    stats = ci_job_stats.build_job_stats(
        [
            (
                1,
                (
                    timed_job("build", queue_wait=120.0),
                    timed_job("build", queue_wait=None),
                    timed_job("never-waited", queue_wait=None),
                ),
            ),
            (2, (timed_job("build", queue_wait=240.0),)),
        ],
        decomposed=2,
    )
    by_name = {job.name: job for job in stats}
    assert by_name["build"].queue_wait_median_seconds == 180.0
    assert by_name["build"].queue_wait_n == 2
    assert by_name["never-waited"].queue_wait_median_seconds is None
    assert by_name["never-waited"].queue_wait_n == 0
    assert by_name["build"].to_dict()["queue_wait_median_seconds"] == 180.0


def raw_run(
    run_id: int,
    *,
    created_min: int,
    wall_min: int,
    event: str = "pull_request",
    branch: str = "feat-x",
) -> dict[str, Any]:
    """One successful first-attempt run row with explicit event/branch."""
    created = BASE - timedelta(minutes=created_min)
    return {
        "id": run_id,
        "path": ".github/workflows/ci.yml",
        "name": "CI",
        "display_title": "Fix the thing",
        "event": event,
        "status": "completed",
        "conclusion": "success",
        "head_branch": branch,
        "head_sha": "204f55d4" + "0" * 32,
        "created_at": created.strftime(FMT),
        "updated_at": (created + timedelta(minutes=wall_min)).strftime(FMT),
        "html_url": f"https://github.com/acme/widgets/actions/runs/{run_id}",
        "run_attempt": 1,
    }


def raw_job(name: str, *, start_min: int, dur_s: int, wait_s: int | None = None) -> dict[str, Any]:
    """One named jobs-API entry; created ``wait_s`` before it started."""
    start = BASE - timedelta(minutes=start_min)
    job: dict[str, Any] = {
        "id": sum(name.encode()) % 10000 + 1,
        "name": name,
        "status": "completed",
        "conclusion": "success",
        "started_at": start.strftime(FMT),
        "completed_at": (start + timedelta(seconds=dur_s)).strftime(FMT),
    }
    if wait_s is not None:
        job["created_at"] = (start - timedelta(seconds=wait_s)).strftime(FMT)
    return job


class FakeGitHub:
    """Scripted ``repo_api`` routing runs-list and jobs paths (no contents)."""

    def __init__(
        self,
        runs: list[dict[str, Any]],
        jobs_by_run: dict[int, list[dict[str, Any]]],
    ) -> None:
        self.runs = runs
        self.jobs_by_run = jobs_by_run

    def repo_api(self, path: str) -> Any:
        if path.startswith("contents/"):
            raise GitHubNotFoundError("no such workflow file")
        jobs_match = re.search(r"actions/runs/(\d+)/jobs", path)
        if jobs_match:
            jobs = self.jobs_by_run.get(int(jobs_match.group(1)), [])
            return {"jobs": jobs, "total_count": len(jobs)}
        page = int(path.rsplit("page=", 1)[1].split("&")[0])
        rows = self.runs if page == 1 else []
        return {"workflow_runs": rows, "total_count": len(rows)}


def queued_fixture() -> FakeGitHub:
    """Two PR runs with queued build jobs + one push run with a huge wait."""
    runs = [
        raw_run(401, created_min=30, wall_min=40),
        raw_run(402, created_min=60, wall_min=35),
        raw_run(403, created_min=90, wall_min=25, event="push", branch="main"),
    ]
    jobs = {
        401: [
            raw_job("build", start_min=29, dur_s=300, wait_s=120),
            raw_job("rust-shard", start_min=25, dur_s=600, wait_s=240),
        ],
        402: [
            raw_job("build", start_min=59, dur_s=360, wait_s=240),
            raw_job("rust-shard", start_min=55, dur_s=660, wait_s=240),
        ],
        403: [raw_job("build", start_min=89, dur_s=300, wait_s=9999)],
    }
    return FakeGitHub(runs, jobs)


def test_queue_waits_compose_with_event_filter() -> None:
    """Filtered samples price queue waits from matching runs' jobs only."""
    stats = ci_stats.compute_stats(
        cast(GitHub, queued_fixture()),
        workflow="ci.yml",
        limit=50,
        events=("pull_request",),
    )
    by_name = {job.name: job for job in stats.jobs}
    assert by_name["build"].queue_wait_median_seconds == 180.0
    assert by_name["build"].queue_wait_n == 2
    assert by_name["build"].median_seconds == 330.0
    assert by_name["rust-shard"].queue_wait_median_seconds == 240.0
    jobs_payload = stats.to_dict()["jobs"]
    assert isinstance(jobs_payload, list)
    build_payload = next(
        job for job in jobs_payload if isinstance(job, dict) and job.get("name") == "build"
    )
    assert build_payload == {
        "name": "build",
        "median_seconds": 330.0,
        "runs": 2,
        "share": 1.0,
        "queue_wait_median_seconds": 180.0,
        "queue_wait_n": 2,
    }


class Out(io.StringIO):
    """StringIO that reports itself as a pipe."""

    def isatty(self) -> bool:
        return False


class Transport:
    """Scripted ``gh`` transport routing runs-list and jobs paths."""

    def __init__(self, fake: FakeGitHub) -> None:
        self.fake = fake

    def __call__(self, args: Sequence[str]) -> str:
        path = next(item for item in args if item.startswith("repos/"))
        assert (
            "actions/workflows/ci.yml/runs?" in path or "/jobs?" in path or "/contents/" in path
        ), path
        return json.dumps(
            self.fake.repo_api(
                path.removeprefix(f"repos/{path.split('/')[1]}/{path.split('/')[2]}/")
            )
        )


def invoke_ci_stats(
    monkeypatch: pytest.MonkeyPatch, fake: FakeGitHub, argv: list[str]
) -> tuple[int, str]:
    """Run the CLI entry point against the fake transport."""
    transport = Transport(fake)
    monkeypatch.setattr(
        GitHub, "_run", lambda self, args, stdin=None, allow_exit_one=False: transport(args)
    )
    arguments = cli.parser().parse_args(["factory", "--repo", "acme/widgets", *argv])
    out = Out()
    code = commands.main(arguments, env={"TERM": "xterm"}, stdout=out, stdin=Out(), executable="sh")
    return code, out.getvalue()


def test_cli_text_adds_queue_median_and_keeps_top_eight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Queue segment rides the existing line; the top-8 cut is unchanged."""
    code, out = invoke_ci_stats(
        monkeypatch, queued_fixture(), ["ci-stats", "--limit", "10", "--event", "pull_request"]
    )
    assert code == 0
    assert "build: median 5m 30s · in 2/2 runs (100%) · queue median 3m 00s" in out
    assert "rust-shard: median 10m 30s · in 2/2 runs (100%) · queue median 4m 00s" in out

    jobs = [
        raw_job(f"job-{index:02d}", start_min=29, dur_s=(index + 1) * 100, wait_s=180)
        for index in range(10)
    ]
    fake = FakeGitHub([raw_run(501, created_min=30, wall_min=40)], {501: jobs})
    code, out = invoke_ci_stats(monkeypatch, fake, ["ci-stats", "--limit", "10"])
    assert code == 0
    assert "job-09:" in out
    assert "queue median 3m 00s" in out
    assert "job-01:" not in out
    assert "job-00:" not in out
