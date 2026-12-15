"""`checks main`: why a branch's product CI fails, without factory worker noise."""

from __future__ import annotations

import io
import json
from collections.abc import Sequence
from typing import Any, cast

import pytest

from rotisserie import cli
from rotisserie.factory_console import commands
from rotisserie.factory_console.github import GitHub
from rotisserie.factory_console.service import checks

TSC_LOG = (
    "2026-11-23T23:20:01.1Z src/unit/ThreadDetailView.test.tsx(746,59): error TS2741: "
    "Property 'evaluator' is missing in type 'X' but required in type 'Y'.\n"
    "2026-11-23T23:20:02.0Z ##[error]Process completed with exit code 1.\n"
)


class Branch:
    repo = "acme/widgets"

    def repo_api(self, route: str) -> Any:
        if route.startswith("actions/runs/55/jobs"):
            return {
                "jobs": [
                    {"id": 1, "name": "Frontend", "conclusion": "failure", "html_url": "j1"},
                    {"id": 2, "name": "Backend", "conclusion": "success", "html_url": "j2"},
                ]
            }
        raise AssertionError(f"unexpected read: {route}")

    def text(self, path: str, **_: object) -> str:
        assert path == "actions/jobs/1/logs"
        return TSC_LOG


def test_typescript_errors_are_named_with_file_and_line() -> None:
    kind, summary, files = checks.summarize_log(TSC_LOG)
    assert kind == "compile"
    assert summary.startswith("src/unit/ThreadDetailView.test.tsx(746,59): error TS2741:")
    assert files == ("src/unit/ThreadDetailView.test.tsx",)


def test_only_the_named_ci_runs_count_on_a_branch_commit() -> None:
    found = checks.failing_checks_at(cast(GitHub, Branch()), "a" * 40, run_ids=[55])
    assert [(item.name, item.kind) for item in found] == [("Frontend", "compile")]


# `checks main` at the CLI: a queued or running product CI must never read as
# "no failing checks" (issue #233). Mirrors the pending cases in
# tests/test_factory_main_health_service.py.

HEAD = "204f55d4" + "0" * 32
RUN_ID = 49435004951
RUN_URL = f"https://github.com/acme/widgets/actions/runs/{RUN_ID}"


def workflow_run(
    status: str, conclusion: str | None = None, *, run_id: int = RUN_ID
) -> dict[str, object]:
    return {
        "id": run_id,
        "path": ".github/workflows/ci.yml",
        "event": "push",
        "head_sha": HEAD,
        "status": status,
        "conclusion": conclusion,
        "html_url": RUN_URL,
    }


class Out(io.StringIO):
    def isatty(self) -> bool:
        return False


class Transport:
    """Scripted `gh` transport for `checks main` on the one workflow."""

    def __init__(
        self,
        runs: list[dict[str, object]],
        jobs_by_run: dict[int, list[dict[str, object]]] | None = None,
        *,
        pr_check_runs: list[dict[str, object]] | None = None,
    ) -> None:
        self.runs = runs
        self.jobs_by_run = jobs_by_run or {}
        self.pr_check_runs = pr_check_runs

    def __call__(self, args: Sequence[str]) -> str:
        argv = list(args)
        if argv[:2] == ["variable", "list"]:
            return "[]"
        if argv[:2] == ["api", "graphql"]:
            # The batched PR-checks read (GraphQL) is the production first
            # path: answer it from the same scripted runs the REST routes
            # below serve, in GraphQL check-run shape.
            if self.pr_check_runs is None:
                return "{}"
            nodes = [
                {
                    "databaseId": int(str(row["id"])),
                    "name": str(row["name"]),
                    "status": str(row["status"]).upper(),
                    "conclusion": (
                        str(row["conclusion"]).upper() if row.get("conclusion") else None
                    ),
                    "detailsUrl": str(row["html_url"]),
                    "completedAt": row.get("completed_at"),
                }
                for row in self.pr_check_runs
            ]
            head = "b" * 40
            return json.dumps(
                {
                    "data": {
                        "repository": {
                            "pullRequest": {
                                "headRefOid": head,
                                "commits": {
                                    "nodes": [
                                        {
                                            "commit": {
                                                "oid": head,
                                                "checkSuites": {
                                                    "pageInfo": {"hasNextPage": False},
                                                    "nodes": [
                                                        {
                                                            "checkRuns": {
                                                                "pageInfo": {"hasNextPage": False},
                                                                "nodes": nodes,
                                                            }
                                                        }
                                                    ],
                                                },
                                            }
                                        }
                                    ]
                                },
                            }
                        }
                    }
                }
            )
        path = next(item for item in argv[1:] if item.startswith("repos/"))
        if "--allow-escape-sequences" in argv:
            assert path.endswith("actions/jobs/1/logs"), argv
            return TSC_LOG
        if path.endswith("branches/main"):
            return json.dumps({"commit": {"sha": HEAD}})
        if "/actions/workflows/ci.yml/runs" in path:
            return json.dumps({"workflow_runs": self.runs})
        if "/actions/runs/" in path and "/jobs" in path:
            run_id = int(path.split("/actions/runs/", 1)[1].split("/")[0])
            return json.dumps({"jobs": self.jobs_by_run.get(run_id, [])})
        if self.pr_check_runs is not None and path.endswith("pulls/777"):
            return json.dumps({"head": {"sha": "b" * 40}})
        if self.pr_check_runs is not None and "/check-runs" in path:
            return json.dumps({"check_runs": self.pr_check_runs})
        raise AssertionError(argv)


def invoke_checks(
    monkeypatch: pytest.MonkeyPatch,
    transport: Transport,
    target: str,
    *,
    as_json: bool = False,
) -> tuple[int, str]:
    monkeypatch.setattr(
        GitHub,
        "_run",
        lambda self, args, stdin=None, allow_exit_one=False: transport(args),
    )
    argv = [
        "factory",
        "--repo",
        "acme/widgets",
        *(["--json"] if as_json else []),
        "checks",
        target,
    ]
    arguments = cli.parser().parse_args(argv)
    out = Out()
    code = commands.main(arguments, env={"TERM": "xterm"}, stdout=out, stdin=Out(), executable="sh")
    return code, out.getvalue()


def invoke_checks_main(
    monkeypatch: pytest.MonkeyPatch,
    runs: list[dict[str, object]],
    jobs_by_run: dict[int, list[dict[str, object]]] | None = None,
    *,
    as_json: bool = False,
) -> tuple[int, str]:
    return invoke_checks(monkeypatch, Transport(runs, jobs_by_run), "main", as_json=as_json)


@pytest.mark.parametrize("status", ["queued", "in_progress"])
def test_checks_main_says_still_running_while_product_ci_is_pending(
    monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    code, out = invoke_checks_main(monkeypatch, [workflow_run(status)])
    assert code == 0
    assert "still running" in out
    assert f"main ({HEAD[:8]})" in out
    assert str(RUN_ID) in out
    assert RUN_URL in out
    assert "no failing checks" not in out


@pytest.mark.parametrize("status", ["queued", "in_progress"])
def test_checks_main_json_reports_the_pending_state(
    monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    code, out = invoke_checks_main(monkeypatch, [workflow_run(status)], as_json=True)
    assert code == 0
    data = json.loads(out)
    assert data["branch"] == "main"
    assert data["head"] == HEAD
    assert data["failing"] == []
    assert data["state"] == "pending"
    assert data["counts"]["pending"] == 1
    assert data["pending"] == [
        {
            "id": RUN_ID,
            "workflow": "ci.yml",
            "event": "push",
            "status": status,
            "conclusion": "",
            "url": RUN_URL,
        }
    ]


def test_checks_main_with_no_product_ci_run_says_it_has_not_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    code, out = invoke_checks_main(monkeypatch, [])
    assert code == 0
    assert "product CI has not run on this commit" in out
    assert "no failing checks" not in out
    code, out = invoke_checks_main(monkeypatch, [], as_json=True)
    assert code == 0
    data = json.loads(out)
    assert data["state"] == "unverified"
    assert data["failing"] == []


def test_checks_main_green_product_ci_still_reports_no_failing_checks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runs = [workflow_run("completed", "success")]
    code, out = invoke_checks_main(monkeypatch, runs)
    assert code == 0
    assert f"main ({HEAD[:8]}): no failing checks" in out
    code, out = invoke_checks_main(monkeypatch, runs, as_json=True)
    assert code == 0
    data = json.loads(out)
    assert data["state"] == "green"
    assert data["counts"]["pending"] == 0


def test_checks_main_red_product_ci_still_names_the_failing_jobs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    jobs = {
        RUN_ID: [
            {"id": 1, "name": "Frontend", "conclusion": "failure", "html_url": "j1"},
            {"id": 2, "name": "Backend", "conclusion": "success", "html_url": "j2"},
        ]
    }
    code, out = invoke_checks_main(
        monkeypatch, [workflow_run("completed", "failure")], jobs_by_run=jobs
    )
    assert code == 0
    assert "1 failing check(s)" in out
    assert "Frontend (compile)" in out
    code, out = invoke_checks_main(
        monkeypatch, [workflow_run("completed", "failure")], jobs_by_run=jobs, as_json=True
    )
    assert code == 0
    data = json.loads(out)
    assert data["state"] == "red"
    assert [item["name"] for item in data["failing"]] == ["Frontend"]


# The same bug on the PR path: a queued check must not read as "no failing
# checks on its current head".

PR_CHECK_RUNS: list[dict[str, object]] = [
    {"id": 91, "name": "ci", "status": "queued", "conclusion": None, "html_url": "u-pending"},
    {"id": 92, "name": "lint", "status": "completed", "conclusion": "success", "html_url": "u2"},
]


def test_checks_pr_says_still_running_while_its_checks_are_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = Transport([], pr_check_runs=PR_CHECK_RUNS)
    code, out = invoke_checks(monkeypatch, transport, "pr:777")
    assert code == 0
    assert "still running" in out and "ci" in out
    assert "no failing checks" not in out
    code, out = invoke_checks(monkeypatch, transport, "pr:777", as_json=True)
    assert code == 0
    data = json.loads(out)
    assert data["failing"] == []
    assert data["pending"] == [{"name": "ci", "url": "u-pending", "status": "queued"}]
