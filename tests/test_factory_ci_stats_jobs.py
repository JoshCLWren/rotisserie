"""``baste ci-stats`` per-job breakdown: ranking, shares, filter composition.

Pins the attribution the aggregate critical-path number lacked: every job
name in the decomposed sample ranked by median duration with its run count
and share, composed with the #627 event/branch filters (a filtered sample
contains only matching runs' jobs), the top-8 text cut with the full ranked
list in JSON, and the empty-jobs edge (no fabricated rows).
"""

from __future__ import annotations

import io
import json
import re
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest

from rotisserie import cli
from rotisserie.factory_console import commands
from rotisserie.factory_console.github import GitHub, GitHubNotFoundError
from rotisserie.factory_console.service import ci_job_stats, ci_stats

ROOT = Path(__file__).resolve().parents[1]
BASE = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)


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
    fmt = "%Y-%m-%dT%H:%M:%SZ"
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
        "created_at": created.strftime(fmt),
        "updated_at": (created + timedelta(minutes=wall_min)).strftime(fmt),
        "html_url": f"https://github.com/acme/widgets/actions/runs/{run_id}",
        "run_attempt": 1,
    }


def raw_job(name: str, *, start_min: int, dur_s: int) -> dict[str, Any]:
    """One named jobs-API entry starting ``start_min`` before BASE."""
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    start = BASE - timedelta(minutes=start_min)
    return {
        "id": sum(name.encode()) % 10000 + 1,
        "name": name,
        "status": "completed",
        "conclusion": "success",
        "started_at": start.strftime(fmt),
        "completed_at": (start + timedelta(seconds=dur_s)).strftime(fmt),
    }


class FakeGitHub:
    """Scripted ``repo_api`` routing runs-list and jobs paths (no contents)."""

    def __init__(
        self,
        runs: list[dict[str, Any]],
        jobs_by_run: dict[int, list[dict[str, Any]]],
    ) -> None:
        self.runs = runs
        self.jobs_by_run = jobs_by_run
        self.calls: list[str] = []

    def repo_api(self, path: str) -> Any:
        self.calls.append(path)
        if path.startswith("contents/"):
            raise GitHubNotFoundError("no such workflow file")
        jobs_match = re.search(r"actions/runs/(\d+)/jobs", path)
        if jobs_match:
            jobs = self.jobs_by_run.get(int(jobs_match.group(1)), [])
            return {"jobs": jobs, "total_count": len(jobs)}
        page = int(path.rsplit("page=", 1)[1].split("&")[0])
        rows = self.runs if page == 1 else []
        return {"workflow_runs": rows, "total_count": len(rows)}


def mixed_jobs_fixture() -> FakeGitHub:
    """Two PR runs (build/rust-shard/ui-audit/docker) + one push run."""
    runs = [
        raw_run(401, created_min=30, wall_min=40),
        raw_run(402, created_min=60, wall_min=35),
        raw_run(403, created_min=90, wall_min=25, event="push", branch="main"),
    ]
    jobs = {
        401: [
            raw_job("build", start_min=29, dur_s=300),
            raw_job("rust-shard", start_min=29, dur_s=600),
            raw_job("ui-audit", start_min=29, dur_s=900),
            raw_job("docker", start_min=29, dur_s=240),
        ],
        402: [
            raw_job("build", start_min=59, dur_s=360),
            raw_job("rust-shard", start_min=59, dur_s=660),
            raw_job("ui-audit", start_min=59, dur_s=780),
            raw_job("docker", start_min=59, dur_s=300),
        ],
        403: [
            raw_job("build", start_min=89, dur_s=300),
            raw_job("push-only", start_min=89, dur_s=5000),
        ],
    }
    return FakeGitHub(runs, jobs)


def test_job_breakdown_ranks_by_median_with_runs_and_share() -> None:
    """Unfiltered: ranked by median desc, with distinct-run counts/shares."""
    stats = ci_stats.compute_stats(cast(GitHub, mixed_jobs_fixture()), workflow="ci.yml", limit=50)
    assert stats.decomposed == 3
    assert [job.name for job in stats.jobs] == [
        "push-only",
        "ui-audit",
        "rust-shard",
        "build",
        "docker",
    ]
    assert [job.median_seconds for job in stats.jobs] == [5000.0, 840.0, 630.0, 300.0, 270.0]
    by_name = {job.name: job for job in stats.jobs}
    assert by_name["build"].runs == 3
    assert by_name["build"].share == 1.0
    assert by_name["ui-audit"].runs == 2
    assert by_name["ui-audit"].share == pytest.approx(2 / 3)
    assert by_name["push-only"].runs == 1
    jobs_payload = stats.to_dict()["jobs"]
    assert isinstance(jobs_payload, list)
    assert jobs_payload[0] == {
        "name": "push-only",
        "median_seconds": 5000.0,
        "runs": 1,
        "share": pytest.approx(1 / 3),
        "queue_wait_median_seconds": None,
        "queue_wait_n": 0,
    }


def test_job_breakdown_composes_with_event_and_branch_filters() -> None:
    """Filtered samples contain only matching runs' jobs and shares."""
    pr_only = ci_stats.compute_stats(
        cast(GitHub, mixed_jobs_fixture()),
        workflow="ci.yml",
        limit=50,
        events=("pull_request",),
    )
    assert pr_only.decomposed == 2
    assert [job.name for job in pr_only.jobs] == ["ui-audit", "rust-shard", "build", "docker"]
    assert all(job.name != "push-only" for job in pr_only.jobs)
    assert pr_only.jobs[2].share == 1.0  # build is in both PR runs

    main_only = ci_stats.compute_stats(
        cast(GitHub, mixed_jobs_fixture()), workflow="ci.yml", limit=50, branches=("main",)
    )
    assert main_only.decomposed == 1
    assert [job.name for job in main_only.jobs] == ["push-only", "build"]
    assert all(job.share == 1.0 for job in main_only.jobs)


def timed_job(name: str, seconds: float) -> ci_stats.CiJob:
    """One timed job row for direct aggregation units."""
    return ci_stats.CiJob(id=1, name=name, started_at="", duration_seconds=seconds, needs=())


def test_build_job_stats_breaks_ties_by_name_and_counts_duplicate_names_once() -> None:
    """Equal medians order by name; a repeated name in one run counts once."""
    tied = ci_job_stats.build_job_stats(
        [
            (1, (timed_job("b-job", 100.0), timed_job("a-job", 100.0))),
            (2, (timed_job("b-job", 100.0), timed_job("a-job", 100.0))),
        ],
        decomposed=2,
    )
    assert [job.name for job in tied] == ["a-job", "b-job"]

    duplicated = ci_job_stats.build_job_stats(
        [(1, (timed_job("x", 10.0), timed_job("x", 30.0))), (2, (timed_job("x", 50.0),))],
        decomposed=2,
    )
    assert duplicated[0].median_seconds == 30.0  # median over occurrences 10/30/50
    assert duplicated[0].runs == 2


def test_no_jobs_anywhere_yields_empty_breakdown() -> None:
    """Runs without usable jobs produce no rows, never fabricated ones."""
    fake = FakeGitHub([raw_run(401, created_min=30, wall_min=40)], {401: []})
    stats = ci_stats.compute_stats(cast(GitHub, fake), workflow="ci.yml", limit=50)
    assert stats.sampled == 1
    assert stats.decomposed == 0
    assert stats.jobs == ()
    assert stats.to_dict()["jobs"] == []


class Out(io.StringIO):
    """StringIO that reports itself as a pipe, like the runs tests."""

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


def ten_job_fixture() -> FakeGitHub:
    """One run with job-00..job-09 at 100s..1000s, for the top-8 text cut."""
    jobs = [
        raw_job(f"job-{index:02d}", start_min=29, dur_s=(index + 1) * 100) for index in range(10)
    ]
    return FakeGitHub([raw_run(501, created_min=30, wall_min=40)], {501: jobs})


def test_cli_text_shows_top_eight_and_json_carries_the_full_ranking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Text cuts at eight rows; JSON lists every ranked job."""
    code, out = invoke_ci_stats(monkeypatch, ten_job_fixture(), ["ci-stats", "--limit", "10"])
    assert code == 0
    assert "Longest jobs by median duration:" in out
    assert "job-09:" in out
    assert "job-02:" in out
    assert "job-01:" not in out
    assert "job-00:" not in out

    code, out = invoke_ci_stats(
        monkeypatch, ten_job_fixture(), ["ci-stats", "--limit", "10", "--json"]
    )
    assert code == 0
    data = json.loads(out)
    assert len(data["jobs"]) == 10
    assert data["jobs"][0] == {
        "name": "job-09",
        "median_seconds": 1000.0,
        "runs": 1,
        "share": 1.0,
        "queue_wait_median_seconds": None,
        "queue_wait_n": 0,
    }
    assert data["jobs"][-1]["name"] == "job-00"
    # Existing figures ride along unchanged beside the new section.
    assert data["wall"]["median_seconds"] == 2400


def test_cli_text_omits_the_breakdown_when_no_run_decomposed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sampled runs without jobs leave the text section out entirely."""
    fake = FakeGitHub([raw_run(401, created_min=30, wall_min=40)], {401: []})
    code, out = invoke_ci_stats(monkeypatch, fake, ["ci-stats", "--limit", "10"])
    assert code == 0
    assert "Longest jobs" not in out


def test_web_ui_renders_the_job_breakdown() -> None:
    """The local web UI surfaces the same ranked jobs from the payload."""
    script = (ROOT / "src" / "rotisserie" / "web_ui.js").read_text(encoding="utf-8")
    assert "d.jobs" in script
    assert "Longest jobs:" in script
