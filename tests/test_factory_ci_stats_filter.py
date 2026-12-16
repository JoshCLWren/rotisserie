"""``baste ci-stats`` event/branch filters: sample narrowing, payload shape.

Pins that ``--event``/``--branch`` (repeatable, OR within a dimension, AND
across dimensions) narrow the sample before every figure is computed, that
filtered payloads name their filters, that unfiltered payloads keep their
previous shape, and that an empty filtered sample reports no numbers
instead of fabricating any.
"""

from __future__ import annotations

import io
import json
import re
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest

from rotisserie import cli, control_contract
from rotisserie.factory_console import commands
from rotisserie.factory_console.github import GitHub, GitHubNotFoundError
from rotisserie.factory_console.service import ci_stats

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


def raw_job(job_id: int, *, start_min: int, dur_s: int) -> dict[str, Any]:
    """One jobs-API entry starting ``start_min`` before BASE."""
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    start = BASE - timedelta(minutes=start_min)
    return {
        "id": job_id,
        "name": "build",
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


def mixed_fixture() -> FakeGitHub:
    """PR/feature (30m), push/main (10m), PR/main (20m), newest first."""
    runs = [
        raw_run(303, created_min=30, wall_min=30, event="pull_request", branch="feat-x"),
        raw_run(302, created_min=60, wall_min=10, event="push", branch="main"),
        raw_run(301, created_min=120, wall_min=20, event="pull_request", branch="main"),
    ]
    jobs = {
        303: [raw_job(1, start_min=29, dur_s=600)],
        302: [raw_job(1, start_min=59, dur_s=120)],
        301: [raw_job(1, start_min=119, dur_s=300)],
    }
    return FakeGitHub(runs, jobs)


def test_event_filter_excludes_push_runs_from_every_figure() -> None:
    """--event pull_request keeps only PR runs in wall/queue/runner alike."""
    stats = ci_stats.compute_stats(
        cast(GitHub, mixed_fixture()), workflow="ci.yml", limit=50, events=("pull_request",)
    )
    assert stats.sampled == 2
    assert stats.run_ids == (303, 301)
    assert stats.wall.median_seconds == 1500  # median of 1800 and 1200
    assert stats.wall.n == 2
    assert stats.queue.median_seconds == 60
    assert stats.queue.n == 2
    assert stats.runner_minutes.median_seconds == 450  # median of 600 and 300
    assert stats.events == ("pull_request",)
    assert stats.branches == ()
    payload = stats.to_dict()
    assert payload["events"] == ["pull_request"]
    assert "branches" not in payload


def test_branch_filter_and_combined_dimensions_intersect() -> None:
    """Branch alone, then event+branch, each narrow the sample further."""
    by_branch = ci_stats.compute_stats(
        cast(GitHub, mixed_fixture()), workflow="ci.yml", limit=50, branches=("main",)
    )
    assert by_branch.run_ids == (302, 301)
    assert by_branch.wall.median_seconds == 900  # median of 600 and 1200

    combined = ci_stats.compute_stats(
        cast(GitHub, mixed_fixture()),
        workflow="ci.yml",
        limit=50,
        events=("pull_request",),
        branches=("main",),
    )
    assert combined.sampled == 1
    assert combined.run_ids == (301,)
    assert combined.wall.median_seconds == 1200
    assert combined.wall.n == 1


def test_repeated_events_match_any_and_dedupe() -> None:
    """Repeated --event values OR together; duplicates collapse in order."""
    stats = ci_stats.compute_stats(
        cast(GitHub, mixed_fixture()),
        workflow="ci.yml",
        limit=50,
        events=("pull_request", "pull_request", "push"),
    )
    assert stats.sampled == 3
    assert stats.events == ("pull_request", "push")


def test_filter_with_no_matches_reports_empty_sample() -> None:
    """A filter matching nothing yields n=0 figures, never fabricated ones."""
    stats = ci_stats.compute_stats(
        cast(GitHub, mixed_fixture()), workflow="ci.yml", limit=50, events=("schedule",)
    )
    assert stats.sampled == 0
    assert stats.run_ids == ()
    assert stats.wall.median_seconds is None
    assert stats.wall.n == 0
    assert stats.window_start == ""
    assert stats.window_end == ""
    assert stats.concurrent_median is None
    payload = stats.to_dict()
    assert payload["sampled"] == 0
    assert payload["events"] == ["schedule"]


def test_unfiltered_payload_shape_is_unchanged() -> None:
    """Without filters the JSON payload carries no filter keys (as before)."""
    stats = ci_stats.compute_stats(cast(GitHub, mixed_fixture()), workflow="ci.yml", limit=50)
    assert stats.sampled == 3
    assert stats.events == ()
    assert stats.branches == ()
    payload = stats.to_dict()
    assert "events" not in payload
    assert "branches" not in payload


@pytest.mark.parametrize(("field", "message"), [("events", "--event"), ("branches", "--branch")])
def test_empty_filter_value_is_refused_before_any_read(field: str, message: str) -> None:
    """An empty --event/--branch value fails before any GitHub read."""
    fake = mixed_fixture()
    with pytest.raises(ValueError, match=message):
        if field == "events":
            ci_stats.compute_stats(cast(GitHub, fake), workflow="ci.yml", limit=50, events=("",))
        else:
            ci_stats.compute_stats(cast(GitHub, fake), workflow="ci.yml", limit=50, branches=("",))
    assert fake.calls == []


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


def test_ci_stats_cli_filters_and_names_them(monkeypatch: pytest.MonkeyPatch) -> None:
    """CLI heading and JSON name the applied filters; unfiltered JSON omits them."""
    code, out = invoke_ci_stats(
        monkeypatch,
        mixed_fixture(),
        ["ci-stats", "--limit", "10", "--event", "pull_request", "--branch", "main"],
    )
    assert code == 0
    assert "1 successful runs (event=pull_request; branch=main)" in out

    code, out = invoke_ci_stats(
        monkeypatch,
        mixed_fixture(),
        ["ci-stats", "--limit", "10", "--event", "pull_request", "--branch", "main", "--json"],
    )
    assert code == 0
    data = json.loads(out)
    assert data["sampled"] == 1
    assert data["events"] == ["pull_request"]
    assert data["branches"] == ["main"]
    assert data["run_ids"] == [301]

    code, out = invoke_ci_stats(
        monkeypatch, mixed_fixture(), ["ci-stats", "--limit", "10", "--json"]
    )
    assert code == 0
    data = json.loads(out)
    assert data["sampled"] == 3
    assert "events" not in data
    assert "branches" not in data


def test_control_contract_builds_ci_stats_filters() -> None:
    """The shared contract passes event/branch through and refuses abuse."""
    assert control_contract.read_command(
        "ci-stats", {"event": "pull_request", "branch": "feat/x"}
    ) == ["ci-stats", "--event", "pull_request", "--branch", "feat/x"]
    for query in (
        {"event": "../evil"},
        {"event": "Pull_Request"},
        {"branch": "a..b"},
        {"branch": "-x"},
    ):
        with pytest.raises(control_contract.InvalidRequest):
            control_contract.read_command("ci-stats", query)
