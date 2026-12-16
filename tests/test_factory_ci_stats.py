"""``baste ci-stats``: CI timing statistics over recent successful runs.

Pins the W4-audit methodology (successful first-attempt sample, wall/queue/
critical-path/residual/runner-minutes decomposition), the bounded request
counts, exclusion-without-fabrication for runs without usable jobs, and the
control-room contract. The jobs-API needs approximation is covered
explicitly: the live payload carries no needs field, so without one the
critical path is the longest single job.
"""

from __future__ import annotations

import base64
import io
import json
import re
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest

from rotisserie import cli, control_contract
from rotisserie.factory_console import commands
from rotisserie.factory_console.github import GitHub, GitHubNotFoundError
from rotisserie.factory_console.service import ci_stats

ROOT = Path(__file__).resolve().parents[1]
BASE = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)


def stamp(minutes: int) -> str:
    """ISO timestamp ``minutes`` before BASE."""
    return (BASE - timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")


def raw_run(
    run_id: int,
    *,
    created_min: int = 60,
    wall_min: int = 20,
    conclusion: str | None = "success",
    attempt: int = 1,
    head_sha: str = "204f55d4" + "0" * 32,
) -> dict[str, Any]:
    """One successful first-attempt run row by default."""
    created = BASE - timedelta(minutes=created_min)
    updated = created + timedelta(minutes=wall_min)
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    return {
        "id": run_id,
        "path": ".github/workflows/ci.yml",
        "name": "CI",
        "display_title": "Fix the thing",
        "event": "pull_request",
        "status": "completed",
        "conclusion": conclusion,
        "head_branch": "main",
        "head_sha": head_sha,
        "created_at": created.strftime(fmt),
        "updated_at": updated.strftime(fmt),
        "html_url": f"https://github.com/acme/widgets/actions/runs/{run_id}",
        "run_attempt": attempt,
    }


def raw_job(
    job_id: int,
    name: str,
    *,
    start_min: int,
    dur_s: int,
    needs: list[Any] | None = None,
) -> dict[str, Any]:
    """One jobs-API entry starting ``start_min`` before BASE."""
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    start = BASE - timedelta(minutes=start_min)
    row: dict[str, Any] = {
        "id": job_id,
        "name": name,
        "status": "completed",
        "conclusion": "success",
        "started_at": start.strftime(fmt),
        "completed_at": (start + timedelta(seconds=dur_s)).strftime(fmt),
    }
    if needs is not None:
        row["needs"] = needs
    return row


class FakeGitHub:
    """Scripted ``repo_api`` routing runs-list, jobs, and contents paths."""

    def __init__(
        self,
        runs: list[dict[str, Any]],
        jobs_by_run: dict[int, list[dict[str, Any]]],
        workflows: dict[tuple[str, str], str] | None = None,
    ) -> None:
        self.runs = runs
        self.jobs_by_run = jobs_by_run
        self.workflows = workflows or {}
        self.calls: list[str] = []

    def repo_api(self, path: str) -> Any:
        self.calls.append(path)
        if path.startswith("contents/"):
            file, _, query = path.removeprefix("contents/.github/workflows/").partition("?")
            text = self.workflows.get((file, query.removeprefix("ref=")))
            if text is None:
                raise GitHubNotFoundError("no such workflow file")
            return {
                "content": base64.b64encode(text.encode()).decode(),
                "encoding": "base64",
            }
        jobs_match = re.search(r"actions/runs/(\d+)/jobs", path)
        if jobs_match:
            jobs = self.jobs_by_run.get(int(jobs_match.group(1)), [])
            return {"jobs": jobs, "total_count": len(jobs)}
        page = int(path.rsplit("page=", 1)[1].split("&")[0])
        rows = self.runs if page == 1 else []
        return {"workflow_runs": rows, "total_count": len(rows)}


def two_run_fixture() -> FakeGitHub:
    """Two runs with hand-computable timings (see module docstring numbers)."""
    runs = [
        raw_run(202, created_min=30, wall_min=15),
        raw_run(201, created_min=60, wall_min=20),
    ]
    jobs = {
        201: [
            raw_job(1, "build", start_min=58, dur_s=300),
            raw_job(2, "test", start_min=57, dur_s=600),
        ],
        202: [
            raw_job(1, "build", start_min=29, dur_s=240),
            raw_job(2, "test", start_min=28, dur_s=480),
        ],
    }
    return FakeGitHub(runs, jobs)


def test_parse_job_durations_and_needs_tokens() -> None:
    """Durations derive from timestamps; needs tokens normalize to strings."""
    job = ci_stats.parse_job(
        raw_job(7, "test", start_min=10, dur_s=90, needs=[3, "build", {"id": 9}])
    )
    assert job.duration_seconds == 90
    assert job.needs == ("3", "build", "9")
    missing = ci_stats.parse_job({"id": 8, "name": "x", "started_at": stamp(5)})
    assert missing.duration_seconds is None
    assert missing.needs == ()


def test_critical_path_without_needs_is_the_longest_job() -> None:
    """The live jobs API returns no needs, so CP degenerates to longest job."""
    jobs = [
        ci_stats.parse_job(raw_job(1, "build", start_min=9, dur_s=300)),
        ci_stats.parse_job(raw_job(2, "test", start_min=8, dur_s=120)),
    ]
    assert ci_stats.critical_path_seconds(jobs) == 300


def test_critical_path_chains_needs_when_present() -> None:
    """With needs edges present, CP sums the longest dependency chain."""
    jobs = [
        ci_stats.parse_job(raw_job(1, "build", start_min=9, dur_s=300)),
        ci_stats.parse_job(raw_job(2, "test", start_min=8, dur_s=120, needs=[1])),
        ci_stats.parse_job(raw_job(3, "audit", start_min=7, dur_s=500, needs=["build"])),
    ]
    # Chains: build->test = 420; build->audit = 800.
    assert ci_stats.critical_path_seconds(jobs) == 800


def test_compute_stats_decomposes_the_sample() -> None:
    """Wall/queue/CP/residual/runner medians match the hand-computed values."""
    fake = two_run_fixture()
    stats = ci_stats.compute_stats(cast(GitHub, fake), workflow="ci.yml", limit=50)
    assert stats.sampled == 2
    assert stats.decomposed == 2
    assert stats.excluded_from_decomposition == 0
    assert stats.wall.median_seconds == 1050
    assert stats.wall.p90_seconds == pytest.approx(1170)
    assert stats.queue.median_seconds == 90
    assert stats.critical_path_longest_single_job.median_seconds == 540
    assert stats.critical_path_needs_graph.n == 0
    assert stats.critical_path_needs_graph.median_seconds is None
    # No sampled job carried needs edges, so the basis must say so in-payload.
    assert stats.critical_path_basis == "longest_single_job"
    assert stats.to_dict()["critical_path_basis"] == "longest_single_job"
    assert stats.residual.median_seconds == 420
    assert stats.runner_minutes.median_seconds == 810
    runner = stats.to_dict()["runner_minutes"]
    assert isinstance(runner, dict)
    assert runner["median_minutes"] == 13.5
    assert stats.concurrent_median == 0
    assert stats.run_ids == (202, 201)
    # Bounded calls: one list page + one jobs call per run + one memoized
    # contents fetch (both runs share workflow+head_sha, fetch 404s here).
    assert len(fake.calls) == 4
    assert len([c for c in fake.calls if c.startswith("contents/")]) == 1


def test_basis_is_needs_graph_when_jobs_carry_needs() -> None:
    """Needs edges in the payload flip the reported basis to needs_graph."""
    fake = FakeGitHub(
        [raw_run(201, created_min=60, wall_min=20)],
        {
            201: [
                raw_job(1, "build", start_min=58, dur_s=300),
                raw_job(2, "test", start_min=57, dur_s=600, needs=[1]),
            ]
        },
    )
    stats = ci_stats.compute_stats(cast(GitHub, fake), workflow="ci.yml", limit=50)
    assert stats.critical_path_basis == "needs_graph"
    assert stats.critical_path_needs_graph.median_seconds == 900
    assert stats.critical_path_longest_single_job.n == 0


def test_sample_filters_attempts_conclusions_and_since() -> None:
    """Only completed successes at attempt 1 inside the window are sampled."""
    fake = FakeGitHub(
        [
            raw_run(4, created_min=30),
            raw_run(3, created_min=20, attempt=2),
            raw_run(2, created_min=10, conclusion="failure"),
            raw_run(1, created_min=120),
        ],
        {4: [raw_job(1, "build", start_min=29, dur_s=60)]},
    )
    since = BASE - timedelta(hours=1)
    runs = ci_stats.sample_runs(cast(GitHub, fake), workflow="ci.yml", limit=50, since=since)
    assert [run.id for run in runs] == [4]


def test_runs_without_jobs_are_excluded_and_counted() -> None:
    """A run with no usable jobs still counts for wall, never fabricated."""
    fake = FakeGitHub(
        [raw_run(202, created_min=30, wall_min=15), raw_run(201, created_min=60, wall_min=20)],
        {202: [raw_job(1, "build", start_min=29, dur_s=240)], 201: []},
    )
    stats = ci_stats.compute_stats(cast(GitHub, fake), workflow="ci.yml", limit=50)
    assert stats.sampled == 2
    assert stats.decomposed == 1
    assert stats.excluded_from_decomposition == 1
    assert stats.wall.n == 2
    assert stats.queue.n == 1


def test_fetch_jobs_gives_up_past_the_page_cap() -> None:
    """More jobs than the page cap returns None instead of a partial set."""

    class Endless(FakeGitHub):
        def repo_api(self, path: str) -> Any:
            self.calls.append(path)
            return {
                "jobs": [raw_job(i, "j", start_min=1, dur_s=1) for i in range(100)],
                "total_count": 999,
            }

    fake = Endless([], {})
    assert ci_stats.fetch_jobs(cast(GitHub, fake), 1) is None
    assert len(fake.calls) == ci_stats.MAX_JOB_PAGES


@pytest.mark.parametrize("limit", [0, 101, True])
def test_limit_is_bounded(limit: object) -> None:
    """Limits outside 1..100 are refused before any read."""
    with pytest.raises(ValueError, match="--limit"):
        ci_stats.compute_stats(cast(GitHub, FakeGitHub([], {})), limit=cast(int, limit))


class Out(io.StringIO):
    """StringIO that reports itself as a pipe, like the runs tests."""

    def isatty(self) -> bool:
        return False


class Transport:
    """Scripted ``gh`` transport routing runs-list and jobs paths."""

    def __init__(self, fake: FakeGitHub) -> None:
        self.fake = fake
        self.paths: list[str] = []

    def __call__(self, args: Sequence[str]) -> str:
        path = next(item for item in args if item.startswith("repos/"))
        self.paths.append(path)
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


def test_ci_stats_text_and_json(monkeypatch: pytest.MonkeyPatch) -> None:
    """Text shows the metric table; JSON carries the same summaries."""
    fake = two_run_fixture()
    code, out = invoke_ci_stats(monkeypatch, fake, ["ci-stats", "--limit", "2"])
    assert code == 0
    assert "CI timing stats for ci.yml in acme/widgets: 2 successful runs" in out
    assert "Wall (created to updated)" in out
    assert "median 17m 30s" in out  # 1050s wall median
    assert "Critical path (longest job)" in out
    assert "longest single job" in out

    code, out = invoke_ci_stats(
        monkeypatch, two_run_fixture(), ["ci-stats", "--limit", "2", "--json"]
    )
    assert code == 0
    data = json.loads(out)
    assert data["command"] == "ci-stats"
    assert data["sampled"] == 2
    assert data["critical_path_basis"] == "longest_single_job"
    assert data["wall"]["median_seconds"] == 1050
    assert data["runner_minutes"]["median_minutes"] == 13.5
    assert data["run_ids"] == [202, 201]


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["ci-stats", "--limit", "101"], "--limit must be between 1 and 100"),
        (["ci-stats", "--limit", "0"], "--limit must be between 1 and 100"),
        (["ci-stats", "--since", "bogus"], "--since takes"),
        (["ci-stats", "--workflow", "../evil"], "--workflow takes"),
        (["ci-stats", "--event", ""], "--event must not be empty"),
    ],
)
def test_ci_stats_refuses_bad_arguments_before_any_read(
    monkeypatch: pytest.MonkeyPatch, argv: list[str], message: str
) -> None:
    """Bad arguments are UsageErrors before any GitHub read happens."""

    def forbidden(args: Sequence[str]) -> str:
        raise AssertionError(f"no GitHub read expected, got {args}")

    monkeypatch.setattr(
        GitHub, "_run", lambda self, args, stdin=None, allow_exit_one=False: forbidden(args)
    )
    arguments = cli.parser().parse_args(["factory", "--repo", "acme/widgets", *argv])
    stream = Out()
    code = commands.main(
        arguments, env={"TERM": "xterm"}, stdout=stream, stdin=Out(), executable="sh"
    )
    assert code == 2
    assert message in stream.getvalue()


def test_parser_defaults_to_the_ci_yml_sample() -> None:
    """Defaults: ci.yml, limit 50, no since window."""
    arguments = cli.parser().parse_args(["factory", "ci-stats"])
    assert arguments.factory_command == "ci-stats"
    assert arguments.workflow == "ci.yml"
    assert arguments.limit is None
    assert arguments.since is None
    assert arguments.event is None
    assert arguments.branch is None


def test_the_control_contract_builds_the_ci_stats_read() -> None:
    """The shared contract builds bounded ci-stats reads and refuses abuse."""
    assert control_contract.read_command("ci-stats", {}) == ["ci-stats"]
    assert control_contract.read_command(
        "ci-stats", {"limit": "10", "workflow": "ci.yml", "since": "3d"}
    ) == ["ci-stats", "--since", "3d", "--limit", "10", "--workflow", "ci.yml"]
    for query in ({"limit": "101"}, {"since": "5w"}, {"workflow": "../evil"}):
        with pytest.raises(control_contract.InvalidRequest):
            control_contract.read_command("ci-stats", query)


def test_both_control_rooms_have_a_ci_stats_control() -> None:
    """Local web UI carries the ci-stats button and its read call."""
    page = (ROOT / "src" / "rotisserie" / "web_ui.html").read_text(encoding="utf-8")
    script = (ROOT / "src" / "rotisserie" / "web_ui.js").read_text(encoding="utf-8")
    assert 'id="ci-stats-read"' in page
    assert 'id="ci-stats-event"' in page
    assert 'id="ci-stats-branch"' in page
    assert 'el("ci-stats-event").value' in script
    assert 'el("ci-stats-branch").value' in script
    assert 'get("ci-stats",p)' in script
    assert "d.events" in script
    assert "critical_path_basis" in script
