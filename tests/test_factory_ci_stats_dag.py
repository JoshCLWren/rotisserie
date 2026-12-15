"""``baste ci-stats`` needs-graph critical path: parsing, basis, bounding.

The jobs API carries no needs, so edges come from the workflow file at
each run's head SHA. These tests pin the extractor subset (fail-closed),
the per-run basis split (graph runs vs longest-job fallbacks, never
silently mixed), reusable-caller fallback, and the one-fetch-per-distinct
(workflow, head_sha) bound.
"""

from __future__ import annotations

import base64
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
from rotisserie.factory_console.service import ci_stats
from rotisserie.factory_console.service.ci_workflow_graph import extract_workflow_graph

BASE = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
SHA_A = "a" * 40
SHA_B = "b" * 40

DIAMOND = """\
name: CI
on: [push]
jobs:
  build:
    steps:
      - run: make build
  test-a:
    needs: build
    steps:
      - run: make a
  test-b:
    needs: [build]
    steps:
      - run: make b
  audit:
    needs:
      - test-a
      - test-b
    steps:
      - run: make audit
"""

REUSABLE = """\
jobs:
  build:
    steps:
      - run: make build
  roll:
    needs: build
    uses: ./.github/workflows/rust-roll.yml
"""


def run_row(run_id: int, sha: str, created_min: int) -> dict[str, Any]:
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    created = BASE - timedelta(minutes=created_min)
    return {
        "id": run_id,
        "path": ".github/workflows/ci.yml",
        "name": "CI",
        "display_title": "Fix",
        "event": "pull_request",
        "status": "completed",
        "conclusion": "success",
        "head_branch": "main",
        "head_sha": sha,
        "created_at": created.strftime(fmt),
        "updated_at": (created + timedelta(minutes=30)).strftime(fmt),
        "html_url": f"https://github.com/acme/widgets/actions/runs/{run_id}",
        "run_attempt": 1,
    }


def job_row(job_id: int, name: str, dur_s: int, start_min: int = 55) -> dict[str, Any]:
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    start = BASE - timedelta(minutes=start_min)
    return {
        "id": job_id,
        "name": name,
        "status": "completed",
        "conclusion": "success",
        "started_at": start.strftime(fmt),
        "completed_at": (start + timedelta(seconds=dur_s)).strftime(fmt),
    }


def diamond_jobs() -> list[dict[str, Any]]:
    # build 300 -> {test-a 100, test-b 400} -> audit 50: CP = 300+400+50.
    return [
        job_row(1, "build", 300),
        job_row(2, "test-a", 100),
        job_row(3, "test-b", 400),
        job_row(4, "audit", 50),
    ]


class FakeGitHub:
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
            # GitHub wraps contents base64 with newlines every 60 chars.
            return {"content": base64.encodebytes(text.encode()).decode(), "encoding": "base64"}
        match = re.search(r"actions/runs/(\d+)/jobs", path)
        if match:
            jobs = self.jobs_by_run.get(int(match.group(1)), [])
            return {"jobs": jobs, "total_count": len(jobs)}
        page = int(path.rsplit("page=", 1)[1].split("&")[0])
        rows = self.runs if page == 1 else []
        return {"workflow_runs": rows, "total_count": len(rows)}

    def contents_calls(self) -> list[str]:
        return [c for c in self.calls if c.startswith("contents/")]


def test_extractor_skips_block_scalar_run_content() -> None:
    # Shell scripts under `run: |` sit at arbitrary deeper indents and are
    # not job structure; odd indents there must not fail the whole graph.
    text = (
        "jobs:\n"
        "  build:\n"
        "    steps:\n"
        "      - run: |\n"
        "             echo odd-indent script line\n"
        '            [[ -z "$X" ]] && exit 1\n'
        "  test:\n"
        "    needs: build\n"
    )
    graph = extract_workflow_graph(text)
    assert graph is not None
    assert graph.needs == {"build": (), "test": ("build",)}


def test_extractor_supports_scalar_inline_and_block_needs() -> None:
    graph = extract_workflow_graph(DIAMOND)
    assert graph is not None
    assert graph.needs == {
        "build": (),
        "test-a": ("build",),
        "test-b": ("build",),
        "audit": ("test-a", "test-b"),
    }
    assert graph.reusable == frozenset()
    reusable = extract_workflow_graph(REUSABLE)
    assert reusable is not None and reusable.reusable == frozenset({"roll"})


@pytest.mark.parametrize(
    "text",
    [
        "on: [push]\n",  # no jobs section
        "jobs:\n\tbuild:\n",  # tab indentation
        "jobs:\n  a:\n    needs: ${{ matrix.x }}\n",
        "jobs:\n  a:\n    needs: >\n      build\n",
        "jobs:\n  a: {needs: [b]}\n",  # inline job mapping outside the subset
        "jobs:\n  a:\n  a:\n",  # duplicate job id
    ],
)
def test_extractor_fails_closed_outside_the_subset(text: str) -> None:
    assert extract_workflow_graph(text) is None


def test_compute_stats_prices_the_diamond_once_per_distinct_sha() -> None:
    fake = FakeGitHub(
        [run_row(202, SHA_A, 30), run_row(201, SHA_A, 60)],
        {202: diamond_jobs(), 201: diamond_jobs()},
        workflows={("ci.yml", SHA_A): DIAMOND},
    )
    stats = ci_stats.compute_stats(cast(GitHub, fake), workflow="ci.yml", limit=50)
    assert stats.critical_path_basis == "needs_graph"
    assert stats.critical_path_needs_graph.median_seconds == 750
    assert stats.critical_path_longest_single_job.n == 0
    # One contents fetch for the shared (workflow, head_sha), not per run.
    assert len(fake.contents_calls()) == 1


def test_compute_stats_splits_mixed_bases_honestly() -> None:
    fake = FakeGitHub(
        [run_row(202, SHA_B, 30), run_row(201, SHA_A, 60)],
        {202: diamond_jobs(), 201: diamond_jobs()},
        workflows={("ci.yml", SHA_A): DIAMOND},  # SHA_B file missing -> fallback
    )
    stats = ci_stats.compute_stats(cast(GitHub, fake), workflow="ci.yml", limit=50)
    assert stats.critical_path_basis == "mixed"
    assert stats.critical_path_needs_graph.n == 1
    assert stats.critical_path_needs_graph.median_seconds == 750
    assert stats.critical_path_longest_single_job.n == 1
    assert stats.critical_path_longest_single_job.median_seconds == 400
    payload = stats.to_dict()
    assert payload["critical_path_basis"] == "mixed"
    graph_summary = payload["critical_path_needs_graph"]
    fallback_summary = payload["critical_path_longest_single_job"]
    assert isinstance(graph_summary, dict) and isinstance(fallback_summary, dict)
    assert graph_summary["n"] == 1
    assert fallback_summary["n"] == 1


def test_reusable_caller_job_falls_back_whole_run() -> None:
    fake = FakeGitHub(
        [run_row(201, SHA_A, 60)],
        {201: [job_row(1, "build", 300), job_row(2, "roll", 900)]},
        workflows={("ci.yml", SHA_A): REUSABLE},
    )
    stats = ci_stats.compute_stats(cast(GitHub, fake), workflow="ci.yml", limit=50)
    assert stats.critical_path_basis == "longest_single_job"
    assert stats.critical_path_longest_single_job.median_seconds == 900
    assert stats.critical_path_needs_graph.n == 0


class Out(io.StringIO):
    def isatty(self) -> bool:
        return False


def test_ci_stats_text_splits_mixed_bases(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeGitHub(
        [run_row(202, SHA_B, 30), run_row(201, SHA_A, 60)],
        {202: diamond_jobs(), 201: diamond_jobs()},
        workflows={("ci.yml", SHA_A): DIAMOND},
    )

    def run_transport(args: Sequence[str], **_kwargs: Any) -> str:
        path = next(item for item in args if item.startswith("repos/"))
        stripped = path.removeprefix(f"repos/{path.split('/')[1]}/{path.split('/')[2]}/")
        return json.dumps(fake.repo_api(stripped))

    monkeypatch.setattr(
        GitHub, "_run", lambda self, args, stdin=None, allow_exit_one=False: run_transport(args)
    )
    arguments = cli.parser().parse_args(
        ["factory", "--repo", "acme/widgets", "ci-stats", "--limit", "2"]
    )
    out = Out()
    code = commands.main(arguments, env={"TERM": "xterm"}, stdout=out, stdin=Out(), executable="sh")
    text = out.getvalue()
    assert code == 0
    assert "Critical path (needs graph)" in text
    assert "Critical path (longest job)" in text
    assert "split by basis" in text
