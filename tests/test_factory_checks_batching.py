"""Batched PR checks: one GraphQL read for head, failing and pending.

``baste checks pr:N`` used to read the PR head, the first page of check
runs (failing), and then every page again (pending) — 2 + pages REST calls
before the per-failing-check job logs. One GraphQL read of the head
commit's check suites replaces all of it when the window is complete;
any failure or incomplete window falls back to those exact REST reads.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

import pytest

from rotisserie.factory_console.github import JSON, GitHub, GitHubError
from rotisserie.factory_console.service import checks

REPO = "acme/widgets"
HEAD = "b" * 40
PR = 42
LOG = (
    "2026-11-23T23:20:01.1Z src/unit/ThreadDetailView.test.tsx(746,59): error TS2741: "
    "Property 'evaluator' is missing in type 'X' but required in type 'Y'.\n"
    "2026-11-23T23:20:02.0Z ##[error]Process completed with exit code 1.\n"
)
COMPLETED = "2026-12-09T15:00:00Z"


@dataclass
class Fake:
    """Scripted ``gh api`` responses; records every call."""

    routes: dict[str, JSON | Callable[[list[str]], JSON]] = field(default_factory=dict)
    texts: dict[str, str] = field(default_factory=dict)
    graphql_handler: Callable[[dict[str, str]], JSON] | None = None
    calls: list[list[str]] = field(default_factory=list)

    def __call__(self, github: GitHub, args: Sequence[str], *, stdin: str | None = None) -> str:
        argv = list(args)
        self.calls.append(argv)
        if argv[0] != "api":
            return ""
        if "graphql" in argv:
            fields = {
                argv[index + 1].split("=", 1)[0]: argv[index + 1].split("=", 1)[1]
                for index, item in enumerate(argv)
                if item == "-f" and index + 1 < len(argv)
            }
            if self.graphql_handler is None:
                return json.dumps({})
            return json.dumps(self.graphql_handler(fields))
        path = next(
            item
            for index, item in enumerate(argv[1:], start=1)
            if not item.startswith("-") and argv[index - 1] not in ("-f", "--method")
        )
        if "--allow-escape-sequences" in argv:
            for prefix, text in self.texts.items():
                if path.endswith(prefix):
                    return text
            return ""
        for pattern, value in self.routes.items():
            if re.search(pattern, path):
                found = value(argv) if callable(value) else value
                return json.dumps(found)
        return json.dumps({})

    def graphql_calls(self) -> list[list[str]]:
        return [call for call in self.calls if "graphql" in call]

    def rest_paths(self) -> list[str]:
        found: list[str] = []
        for call in self.calls:
            if "graphql" in call:
                continue
            found.extend(item for item in call if item.startswith("repos/"))
        return found


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> Fake:
    found = Fake()
    monkeypatch.setattr(
        GitHub,
        "_run",
        lambda self, args, stdin=None, allow_exit_one=False: found(self, args),
    )
    return found


def graphql_run(database_id: int, name: str, status: str, conclusion: str | None) -> JSON:
    return {
        "databaseId": database_id,
        "name": name,
        "status": status,
        "conclusion": conclusion,
        "detailsUrl": f"https://github.com/{REPO}/actions/runs/1/job/{database_id}",
        "completedAt": COMPLETED if conclusion else None,
    }


def run_url(database_id: int) -> str:
    return f"https://github.com/{REPO}/actions/runs/1/job/{database_id}"


def rest_run(database_id: int, name: str, status: str, conclusion: str | None) -> JSON:
    return {
        "id": database_id,
        "name": name,
        "status": status,
        "conclusion": conclusion,
        "html_url": run_url(database_id),
        "completed_at": COMPLETED if conclusion else None,
    }


# The same five runs in both shapes, deliberately unordered in GraphQL:
# a newer failed "tests" attempt (300) over an older one (250), "lint"
# still running at its newest attempt (200) over a finished one (150).
GRAPHQL_SUITES: list[JSON] = [
    {
        "checkRuns": {
            "pageInfo": {"hasNextPage": False},
            "nodes": [
                graphql_run(100, "build", "COMPLETED", "SUCCESS"),
                graphql_run(300, "tests", "COMPLETED", "FAILURE"),
            ],
        }
    },
    {
        "checkRuns": {
            "pageInfo": {"hasNextPage": False},
            "nodes": [
                graphql_run(250, "tests", "COMPLETED", "FAILURE"),
                graphql_run(200, "lint", "IN_PROGRESS", None),
                graphql_run(150, "lint", "COMPLETED", "SUCCESS"),
            ],
        }
    },
]
REST_RUNS: list[JSON] = [
    rest_run(300, "tests", "completed", "failure"),
    rest_run(250, "tests", "completed", "failure"),
    rest_run(200, "lint", "in_progress", None),
    rest_run(150, "lint", "completed", "success"),
    rest_run(100, "build", "completed", "success"),
]


def graphql_payload(*, suites_has_next: bool = False) -> JSON:
    return {
        "data": {
            "repository": {
                "pullRequest": {
                    "headRefOid": HEAD,
                    "commits": {
                        "nodes": [
                            {
                                "commit": {
                                    "oid": HEAD,
                                    "checkSuites": {
                                        "pageInfo": {"hasNextPage": suites_has_next},
                                        "nodes": GRAPHQL_SUITES,
                                    },
                                }
                            }
                        ]
                    },
                }
            }
        }
    }


def stub_rest(fake: Fake) -> None:
    fake.routes[rf"pulls/{PR}$"] = {"head": {"sha": HEAD}}
    fake.routes[rf"commits/{HEAD}/check-runs"] = {"check_runs": REST_RUNS}
    fake.texts["actions/jobs/300/logs"] = LOG


def expected() -> tuple[list[checks.FailingCheck], list[checks.PendingCheck]]:
    failing = checks.FailingCheck(
        "tests",
        run_url(300),
        "compile",
        "src/unit/ThreadDetailView.test.tsx(746,59): error TS2741: "
        "Property 'evaluator' is missing in type 'X' but required in type 'Y'.",
        ("src/unit/ThreadDetailView.test.tsx",),
        COMPLETED,
    )
    pending = checks.PendingCheck("lint", run_url(200), "in_progress")
    return [failing], [pending]


def test_pr_checks_batched_reads_head_failing_and_pending_in_one_call(fake: Fake) -> None:
    fake.graphql_handler = lambda fields: graphql_payload()
    stub_rest(fake)

    failing, pending = checks.pr_checks(GitHub(REPO), PR)

    assert (failing, pending) == expected()
    # Before: head + failing page + pending pages + one log = 4 REST calls.
    # Now: one GraphQL call and the one unavoidable per-failing-check log.
    assert len(fake.graphql_calls()) == 1
    query = next(
        arg[len("query=") :]
        for call in fake.graphql_calls()
        for arg in call
        if arg.startswith("query=")
    )
    assert "pullRequest(number: $number)" in query
    assert "commits(last: 1)" in query
    assert "checkSuites(first: 100)" in query and "checkRuns(first: 100)" in query
    paths = fake.rest_paths()
    assert not any("/pulls/" in path or "/check-runs" in path for path in paths)
    assert [path for path in paths if "/logs" in path] == [f"repos/{REPO}/actions/jobs/300/logs"]


def test_pr_checks_incomplete_window_falls_back_to_the_rest_reads(fake: Fake) -> None:
    fake.graphql_handler = lambda fields: graphql_payload(suites_has_next=True)
    stub_rest(fake)

    failing, pending = checks.pr_checks(GitHub(REPO), PR)

    assert (failing, pending) == expected()
    assert len(fake.graphql_calls()) == 1
    paths = fake.rest_paths()
    assert any(path.endswith(f"/pulls/{PR}") for path in paths)
    # Failing reads page 1; pending re-reads every page (one here).
    assert len([path for path in paths if "/check-runs" in path]) == 2
    assert any("/actions/jobs/300/logs" in path for path in paths)


def test_pr_checks_graphql_refusal_falls_back_to_the_rest_reads(fake: Fake) -> None:
    def refused(fields: dict[str, str]) -> JSON:
        raise GitHubError("GraphQL is not available to this login")

    fake.graphql_handler = refused
    stub_rest(fake)

    failing, pending = checks.pr_checks(GitHub(REPO), PR)

    assert (failing, pending) == expected()
    assert len(fake.graphql_calls()) == 1
    assert any(path.endswith(f"/pulls/{PR}") for path in fake.rest_paths())


def test_pr_checks_without_logs_reads_no_job_logs(fake: Fake) -> None:
    fake.graphql_handler = lambda fields: graphql_payload()
    stub_rest(fake)

    failing, pending = checks.pr_checks(GitHub(REPO), PR, read_logs=False)

    assert failing == [
        checks.FailingCheck(
            "tests",
            run_url(300),
            "other",
            "the check failed; see its log",
            (),
            COMPLETED,
        )
    ]
    assert pending == expected()[1]
    assert not any("/logs" in path for path in fake.rest_paths())
    assert len(fake.graphql_calls()) == 1
