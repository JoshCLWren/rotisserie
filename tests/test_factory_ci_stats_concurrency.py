"""``baste ci-stats`` concurrency histogram: reconstructed overlap curve.

Pins the half-open ``[created_at, updated_at)`` reconstruction (max
simultaneous sampled runs, time-share buckets 0..5/6+, starts behind
saturation), honest censoring of in-flight runs at the latest sampled
timestamp, empty-sample behaviour, filtered-sample composition through
``compute_stats``, and the unchanged concurrent-median figure now living
in ``service.ci_concurrency``.
"""

from __future__ import annotations

import io
import json
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest

from rotisserie import cli
from rotisserie.factory_console import commands
from rotisserie.factory_console.github import GitHub, GitHubNotFoundError
from rotisserie.factory_console.service import ci_concurrency, ci_stats
from rotisserie.factory_console.service.workflow_runs import WorkflowRun

BASE = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
FMT = "%Y-%m-%dT%H:%M:%SZ"


def make_run(
    run_id: int,
    *,
    start_min: int,
    end_min: int,
    status: str = "completed",
    conclusion: str = "success",
    event: str = "pull_request",
    branch: str = "feat-x",
) -> WorkflowRun:
    """One sampled run spanning minute offsets ``[start_min, end_min)`` from BASE."""
    return WorkflowRun(
        id=run_id,
        workflow="CI",
        workflow_file="ci.yml",
        title="Fix the thing",
        event=event,
        status=status,
        conclusion=conclusion,
        branch=branch,
        head_sha="abc123",
        created_at=(BASE + timedelta(minutes=start_min)).strftime(FMT),
        updated_at=(BASE + timedelta(minutes=end_min)).strftime(FMT),
        url=f"https://github.com/acme/widgets/actions/runs/{run_id}",
        run_attempt=1,
        duration_seconds=None,
    )


def assert_shares_sum_to_100(hist: ci_concurrency.ConcurrencyHistogram) -> None:
    """Bucket percents partition the window (rounding rule: unrounded floats)."""
    assert abs(sum(hist.time_share_percent) - 100.0) < 1e-9


def test_overlapping_intervals_split_window_time() -> None:
    hist = ci_concurrency.build_concurrency_histogram(
        [make_run(1, start_min=0, end_min=10), make_run(2, start_min=5, end_min=15)]
    )
    assert hist is not None
    assert hist.max_concurrent == 2
    assert hist.window_seconds == 900
    assert hist.time_share_percent[0] == 0.0
    assert hist.time_share_percent[1] == pytest.approx(200 / 3)
    assert hist.time_share_percent[2] == pytest.approx(100 / 3)
    assert hist.starts_at_or_above_cap == 0
    assert hist.censored_runs == 0
    assert_shares_sum_to_100(hist)


def test_exact_boundary_touch_is_not_overlap() -> None:
    """A run starting exactly as six others end begins behind none of them."""
    runs = [make_run(i, start_min=0, end_min=10) for i in range(1, 7)]
    runs.append(make_run(7, start_min=10, end_min=20))
    hist = ci_concurrency.build_concurrency_histogram(runs)
    assert hist is not None
    assert hist.max_concurrent == 6
    assert hist.starts_at_or_above_cap == 0
    assert hist.time_share_percent[1] == pytest.approx(50.0)
    assert hist.time_share_percent[6] == pytest.approx(50.0)
    assert_shares_sum_to_100(hist)


def test_start_inside_saturation_counts_once() -> None:
    """Six simultaneous starts never count each other; the seventh, later, does."""
    runs = [make_run(i, start_min=0, end_min=10) for i in range(1, 7)]
    runs.append(make_run(7, start_min=9, end_min=20))
    hist = ci_concurrency.build_concurrency_histogram(runs)
    assert hist is not None
    assert hist.max_concurrent == 7
    assert hist.starts_at_or_above_cap == 1


def test_staggered_saturation_shares_sum_to_100() -> None:
    runs = [make_run(i, start_min=i - 1, end_min=60) for i in range(1, 8)]
    hist = ci_concurrency.build_concurrency_histogram(runs)
    assert hist is not None
    assert hist.max_concurrent == 7
    assert hist.starts_at_or_above_cap == 1
    assert hist.time_share_percent[0] == 0.0
    for bucket in range(1, 6):
        assert hist.time_share_percent[bucket] == pytest.approx(100 / 60)
    # The [5, 6) minute at exactly six active also lands in the 6+ bucket.
    assert hist.time_share_percent[6] == pytest.approx(5500 / 60)
    assert_shares_sum_to_100(hist)
    payload = hist.to_dict()
    assert payload["max_concurrent"] == 7
    assert payload["starts_at_or_above_6"] == 1
    assert payload["censored_runs"] == 0
    shares = payload["time_share_percent"]
    assert isinstance(shares, dict)
    assert set(shares) == {"0", "1", "2", "3", "4", "5", "6+"}


def test_censored_in_flight_run_extends_to_latest_sampled_timestamp() -> None:
    """An in-flight run is censored at the sample's latest updated_at (a floor)."""
    runs = [
        make_run(1, start_min=0, end_min=10),
        make_run(2, start_min=5, end_min=8, status="in_progress", conclusion=""),
        make_run(3, start_min=10, end_min=20),
    ]
    hist = ci_concurrency.build_concurrency_histogram(runs)
    assert hist is not None
    assert hist.censored_runs == 1
    assert hist.window_seconds == 1200
    assert hist.max_concurrent == 2
    assert hist.time_share_percent[1] == pytest.approx(25.0)
    assert hist.time_share_percent[2] == pytest.approx(75.0)
    assert_shares_sum_to_100(hist)


def test_empty_and_unusable_samples_yield_none() -> None:
    assert ci_concurrency.build_concurrency_histogram([]) is None
    blank = replace(make_run(1, start_min=0, end_min=10), created_at="", updated_at="")
    assert ci_concurrency.build_concurrency_histogram([blank]) is None


def test_zero_duration_run_is_active_nowhere() -> None:
    runs = [make_run(1, start_min=0, end_min=10), make_run(2, start_min=5, end_min=5)]
    hist = ci_concurrency.build_concurrency_histogram(runs)
    assert hist is not None
    assert hist.max_concurrent == 1
    assert hist.time_share_percent[1] == pytest.approx(100.0)
    assert hist.starts_at_or_above_cap == 0


def test_concurrent_median_moved_unchanged() -> None:
    """The pre-existing median figure keeps its exact inclusive counting."""
    runs = [make_run(1, start_min=0, end_min=10), make_run(2, start_min=5, end_min=15)]
    assert ci_concurrency.concurrent_median(runs) == 0.5
    assert ci_concurrency.concurrent_median(runs[:1]) is None
    assert ci_concurrency.concurrent_median([]) is None


def raw_run(
    run_id: int, *, start_min: int, end_min: int, event: str = "pull_request"
) -> dict[str, Any]:
    """One successful first-attempt runs-API row spanning minute offsets."""
    return {
        "id": run_id,
        "path": ".github/workflows/ci.yml",
        "name": "CI",
        "display_title": "Fix the thing",
        "event": event,
        "status": "completed",
        "conclusion": "success",
        "head_branch": "feat-x",
        "head_sha": "204f55d4" + "0" * 32,
        "created_at": (BASE + timedelta(minutes=start_min)).strftime(FMT),
        "updated_at": (BASE + timedelta(minutes=end_min)).strftime(FMT),
        "html_url": f"https://github.com/acme/widgets/actions/runs/{run_id}",
        "run_attempt": 1,
    }


class FakeGitHub:
    """Scripted ``repo_api``: runs list on page 1, no jobs, no contents."""

    def __init__(self, runs: list[dict[str, Any]]) -> None:
        self.runs = runs

    def repo_api(self, path: str) -> Any:
        if path.startswith("contents/"):
            raise GitHubNotFoundError("no such workflow file")
        if "/jobs?" in path:
            return {"jobs": [], "total_count": 0}
        page = int(path.rsplit("page=", 1)[1].split("&")[0])
        rows = self.runs if page == 1 else []
        return {"workflow_runs": rows, "total_count": len(rows)}


def overlapping_fixture() -> FakeGitHub:
    """Two overlapping PR runs plus a long push run; newest first."""
    return FakeGitHub(
        [
            raw_run(3, start_min=0, end_min=60, event="push"),
            raw_run(2, start_min=10, end_min=40),
            raw_run(1, start_min=0, end_min=30),
        ]
    )


def test_histogram_composes_with_event_filter() -> None:
    """The histogram is built over the filtered sample, like every figure."""
    filtered = ci_stats.compute_stats(
        cast(GitHub, overlapping_fixture()),
        workflow="ci.yml",
        limit=50,
        events=("pull_request",),
    )
    assert filtered.concurrency is not None
    assert filtered.concurrency.max_concurrent == 2
    assert filtered.concurrency.censored_runs == 0
    assert filtered.concurrency.time_share_percent[1] == pytest.approx(50.0)
    assert filtered.concurrency.time_share_percent[2] == pytest.approx(50.0)
    assert filtered.concurrent_median == 0.5

    unfiltered = ci_stats.compute_stats(
        cast(GitHub, overlapping_fixture()), workflow="ci.yml", limit=50
    )
    assert unfiltered.concurrency is not None
    assert unfiltered.concurrency.max_concurrent == 3
    payload = unfiltered.to_dict()
    assert payload["concurrency"] is not None
    assert payload["concurrent_median"] == unfiltered.concurrent_median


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
        assert "actions/workflows/ci.yml/runs?" in path or "/jobs?" in path, path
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


def test_ci_stats_cli_renders_concurrency_section(monkeypatch: pytest.MonkeyPatch) -> None:
    code, out = invoke_ci_stats(
        monkeypatch, overlapping_fixture(), ["ci-stats", "--limit", "10", "--event", "pull_request"]
    )
    assert code == 0
    assert "Concurrency over sampled runs (max 2 active):" in out
    assert "Time at 0/1/2/3/4/5/6+ active:" in out
    assert "Starts while ≥6 already active: 0" in out

    code, out = invoke_ci_stats(
        monkeypatch,
        overlapping_fixture(),
        ["ci-stats", "--limit", "10", "--event", "pull_request", "--json"],
    )
    assert code == 0
    data = json.loads(out)
    concurrency = data["concurrency"]
    assert concurrency["max_concurrent"] == 2
    assert concurrency["starts_at_or_above_6"] == 0
    assert concurrency["censored_runs"] == 0
    assert concurrency["window_seconds"] == 2400
    assert concurrency["time_share_percent"]["2"] == pytest.approx(50.0)
