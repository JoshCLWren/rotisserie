"""``baste prs --ready``: merge-readiness classification, batching and rendering."""

from __future__ import annotations

import io
import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

import pytest

from rotisserie import control_contract as contract
from rotisserie.factory_console.commands.prs_ready import _show_ready
from rotisserie.factory_console.github import JSON, GitHub, GitHubError, Obj
from rotisserie.factory_console.service import pr_ready
from rotisserie.factory_console.service.pr_ready import CheckCounts
from rotisserie.factory_console.ui import Console

REPO = "acme/widgets"
HEAD = "a" * 40


@dataclass
class Fake:
    """Scripted ``gh`` responses keyed by regex; records every call."""

    routes: dict[str, JSON | Callable[[list[str]], JSON]] = field(default_factory=dict)
    calls: list[list[str]] = field(default_factory=list)

    def __call__(self, github: GitHub, args: Sequence[str], *, stdin: str | None = None) -> str:
        argv = list(args)
        self.calls.append(argv)
        if argv[0] != "api":
            return ""
        path = next(
            item
            for index, item in enumerate(argv[1:], start=1)
            if not item.startswith("-") and argv[index - 1] not in ("-f", "--method")
        )
        for pattern, value in self.routes.items():
            if re.search(pattern, path):
                found = value(argv) if callable(value) else value
                return json.dumps(found)
        return json.dumps({"check_runs": []} if "check-runs" in path else {})


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> Fake:
    found = Fake()
    monkeypatch.setattr(GitHub, "_run", lambda self, args, stdin=None: found(self, args))
    return found


def open_node(
    number: int,
    *,
    base: str = "main",
    draft: bool = False,
    mergeable: str = "MERGEABLE",
    rollup: str = "SUCCESS",
    head: str = HEAD,
) -> Obj:
    return {
        "number": number,
        "title": f"Pull request {number}",
        "url": f"https://github.com/{REPO}/pull/{number}",
        "isDraft": draft,
        "mergeable": mergeable,
        "baseRefName": base,
        "headRefOid": head,
        "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": rollup}}}]},
    }


def run_row(name: str, status: str, conclusion: str, ident: int = 1) -> Obj:
    return {
        "databaseId": ident,
        "name": name,
        "status": status,
        "conclusion": conclusion,
    }


def enumeration(*rows: Obj) -> JSON:
    return {
        "data": {
            "repository": {
                "pullRequests": {
                    "totalCount": len(rows),
                    "pageInfo": {"hasNextPage": False},
                    "nodes": list(rows),
                }
            }
        }
    }


def detail_node(runs: Sequence[Obj], *, head: str = HEAD) -> Obj:
    return {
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
                                        "nodes": list(runs),
                                    }
                                }
                            ],
                        },
                    }
                }
            ]
        },
    }


def detail_response(details: dict[int, Obj]) -> Callable[[list[str]], JSON]:
    def respond(argv: list[str]) -> JSON:
        query = next(arg[len("query=") :] for arg in argv if arg.startswith("query="))
        numbers = [int(n) for n in re.findall(r"pr(\d+): pullRequest", query)]
        return {
            "data": {
                "repository": {
                    f"pr{number}": details.get(number, detail_node([])) for number in numbers
                }
            }
        }

    return respond


GREEN = [
    run_row("CI Summary", "COMPLETED", "SUCCESS", 3),
    run_row("unit tests", "COMPLETED", "SUCCESS", 2),
    run_row("lint", "COMPLETED", "SKIPPED", 1),
]


def test_classify_precedence_and_ready_rule() -> None:
    green = CheckCounts(passed=2, failed=0, pending=0)
    assert (
        pr_ready.classify(
            base="main", draft=False, mergeable="MERGEABLE", counts=green, ci_summary="SUCCESS"
        )
        == "ready"
    )
    # No CI Summary run on the head yet does not prove "incl. CI Summary".
    assert (
        pr_ready.classify(base="main", draft=False, mergeable="MERGEABLE", counts=green)
        == "pending"
    )
    assert (
        pr_ready.classify(
            base="main",
            draft=False,
            mergeable="MERGEABLE",
            counts=CheckCounts(passed=2, pending=1),
        )
        == "pending"
    )
    assert (
        pr_ready.classify(
            base="main",
            draft=False,
            mergeable="MERGEABLE",
            counts=CheckCounts(failed=0, pending=0),
        )
        == "pending"
    )
    assert (
        pr_ready.classify(
            base="main",
            draft=False,
            mergeable="MERGEABLE",
            counts=CheckCounts(passed=2, failed=1),
        )
        == "failed"
    )
    # A failed CI Summary blocks even when the counted runs are green.
    assert (
        pr_ready.classify(
            base="main", draft=False, mergeable="MERGEABLE", counts=green, ci_summary="FAILURE"
        )
        == "failed"
    )
    assert (
        pr_ready.classify(
            base="main", draft=False, mergeable="MERGEABLE", counts=green, ci_summary="SKIPPED"
        )
        == "pending"
    )
    assert (
        pr_ready.classify(base="feature/stack", draft=False, mergeable="MERGEABLE", counts=green)
        == "stacked"
    )
    assert (
        pr_ready.classify(base="main", draft=True, mergeable="CONFLICTING", counts=green) == "draft"
    )
    assert (
        pr_ready.classify(
            base="main", draft=False, mergeable="CONFLICTING", counts=CheckCounts(failed=1)
        )
        == "conflicting"
    )
    assert (
        pr_ready.classify(base="main", draft=False, mergeable="UNKNOWN", counts=green) == "pending"
    )
    # Failing checks outrank uncomputed mergeability: the failure is named.
    assert (
        pr_ready.classify(
            base="main",
            draft=False,
            mergeable="UNKNOWN",
            counts=CheckCounts(passed=1, failed=1),
        )
        == "failed"
    )
    # Unverified detail: a green rollup alone never claims ready.
    assert (
        pr_ready.classify(base="main", draft=False, mergeable="MERGEABLE", rollup="SUCCESS")
        == "pending"
    )
    assert (
        pr_ready.classify(base="main", draft=False, mergeable="MERGEABLE", rollup="FAILURE")
        == "failed"
    )


def test_summarize_runs_takes_latest_per_name_and_counts_honestly() -> None:
    runs: list[Obj] = [
        {"id": 1, "name": "unit tests", "status": "completed", "conclusion": "failure"},
        {"id": 2, "name": "unit tests", "status": "completed", "conclusion": "success"},
        {"id": 3, "name": "CI Summary", "status": "completed", "conclusion": "success"},
        {"id": 4, "name": "slow", "status": "in_progress", "conclusion": ""},
        {"id": 5, "name": "docs", "status": "completed", "conclusion": "neutral"},
    ]
    counts, ci_summary = pr_ready.summarize_runs(runs)
    assert counts.to_dict() == {"pass": 2, "fail": 0, "pending": 1}
    assert ci_summary == "SUCCESS"


def test_read_classifies_every_pr_and_batches_detail_reads(fake: Fake) -> None:
    rows = [
        open_node(1),
        open_node(2),
        open_node(3),
        open_node(4, mergeable="CONFLICTING"),
        open_node(5, draft=True),
        open_node(6, base="feature/stack"),
    ]
    details = {
        1: detail_node(GREEN),
        2: detail_node([run_row("CI Summary", "IN_PROGRESS", "", 1)]),
        3: detail_node(
            [
                run_row("CI Summary", "COMPLETED", "FAILURE", 2),
                run_row("unit tests", "COMPLETED", "SUCCESS", 1),
            ]
        ),
    }

    def respond(argv: list[str]) -> JSON:
        query = next(arg[len("query=") :] for arg in argv if arg.startswith("query="))
        if "pullRequests" in query:
            return enumeration(*rows)
        return detail_response(details)(argv)

    fake.routes["graphql"] = respond
    report = pr_ready.read(GitHub(REPO))

    assert report.by_class == {
        "ready": 1,
        "pending": 1,
        "failed": 1,
        "conflicting": 1,
        "draft": 1,
        "stacked": 1,
    }
    ready = report.ready
    assert [pull.number for pull in ready] == [1]
    data = ready[0].to_dict()
    assert data["head_short"] == HEAD[:8]
    assert data["base"] == "main"
    assert data["check_counts"] == {"pass": 2, "fail": 0, "pending": 0}
    assert data["ci_summary"] == "SUCCESS"
    assert data["mergeable"] == "MERGEABLE"
    # One enumeration plus one detail batch for the three candidates;
    # the conflicting, draft and stacked PRs paid no detail read.
    assert len(fake.calls) == 2
    detail_query = next(
        arg[len("query=") :]
        for call in fake.calls
        for arg in call
        if arg.startswith("query=") and "checkRuns" in arg
    )
    for excluded in (4, 5, 6):
        assert f"pr{excluded}: pullRequest" not in detail_query
    assert report.to_dict()["ready_count"] == 1


def test_read_batches_eleven_candidates_into_two_detail_requests(fake: Fake) -> None:
    rows = [open_node(number) for number in range(1, 12)]
    details = {number: detail_node(GREEN) for number in range(1, 12)}

    def respond(argv: list[str]) -> JSON:
        query = next(arg[len("query=") :] for arg in argv if arg.startswith("query="))
        if "pullRequests" in query:
            return enumeration(*rows)
        return detail_response(details)(argv)

    fake.routes["graphql"] = respond
    report = pr_ready.read(GitHub(REPO))

    assert report.by_class["ready"] == 11
    assert report.detail_batches == 2
    assert len(fake.calls) == 3


def test_batch_failure_falls_back_to_the_rest_read_at_the_enumerated_head(
    fake: Fake,
) -> None:
    rows = [open_node(7)]

    def respond(argv: list[str]) -> JSON:
        query = next(arg[len("query=") :] for arg in argv if arg.startswith("query="))
        if "pullRequests" in query:
            return enumeration(*rows)
        raise GitHubError("GraphQL refused the batch")

    fake.routes["graphql"] = respond
    fake.routes[r"check-runs"] = {
        "check_runs": [
            {
                "id": 9,
                "name": "CI Summary",
                "status": "completed",
                "conclusion": "success",
                "html_url": "https://example.invalid/9",
            },
            {
                "id": 8,
                "name": "unit tests",
                "status": "completed",
                "conclusion": "success",
                "html_url": "https://example.invalid/8",
            },
        ]
    }
    report = pr_ready.read(GitHub(REPO))

    assert [pull.number for pull in report.ready] == [7]
    assert report.ready[0].ci_summary == "SUCCESS"
    assert any("check-runs" in arg for call in fake.calls for arg in call)


def test_detail_for_a_moved_head_is_discarded_not_claimed_ready(fake: Fake) -> None:
    rows = [open_node(8)]

    def respond(argv: list[str]) -> JSON:
        query = next(arg[len("query=") :] for arg in argv if arg.startswith("query="))
        if "pullRequests" in query:
            return enumeration(*rows)
        # The batch read a newer head than the enumeration saw.
        return detail_response({8: detail_node(GREEN, head="b" * 40)})(argv)

    fake.routes["graphql"] = respond
    fake.routes[r"check-runs"] = {"check_runs": []}
    report = pr_ready.read(GitHub(REPO))

    assert report.ready == ()
    assert report.by_class["pending"] == 1
    assert report.pulls[0].counts is not None
    assert report.pulls[0].counts.to_dict() == {"pass": 0, "fail": 0, "pending": 0}


def test_text_and_json_agree_on_the_ready_list(fake: Fake) -> None:
    rows = [open_node(1), open_node(2, rollup="FAILURE")]
    details = {
        1: detail_node(GREEN),
        2: detail_node([run_row("unit tests", "COMPLETED", "FAILURE", 1)]),
    }

    def respond(argv: list[str]) -> JSON:
        query = next(arg[len("query=") :] for arg in argv if arg.startswith("query="))
        if "pullRequests" in query:
            return enumeration(*rows)
        return detail_response(details)(argv)

    fake.routes["graphql"] = respond
    report = pr_ready.read(GitHub(REPO))

    payload: dict[str, object] = json.loads(json.dumps(report.to_dict()))
    ready_payload = payload["ready"]
    assert isinstance(ready_payload, list)
    stream = io.StringIO()
    _show_ready(Console(stream), report)
    text = stream.getvalue()

    table_numbers = [
        int(line.split()[0].strip("#"))
        for line in text.splitlines()
        if line.strip().startswith("#") and line.split()[0].strip("#").isdigit()
    ]
    json_numbers = [row["number"] for row in ready_payload if isinstance(row, dict)]
    assert table_numbers == json_numbers
    assert f"({payload['ready_count']} of {payload['open']} open)" in text
    by_class = payload["by_class"]
    assert isinstance(by_class, dict)
    for name, count in by_class.items():
        assert f"{pr_ready.CLASS_TEXT[str(name)]} {count}" in text
    ready_row = next(row for row in ready_payload if isinstance(row, dict) and row["number"] == 1)
    assert isinstance(ready_row, dict)
    assert str(ready_row["head_short"]) in text
    assert str(ready_row["ci_summary"]) in text
    counts = ready_row["check_counts"]
    assert isinstance(counts, dict)
    assert f"{counts['pass']} pass / {counts['fail']} fail / {counts['pending']} pending" in text


def test_control_contract_builds_the_ready_flag() -> None:
    assert contract.read_command("prs", {"ready": "true"}) == ["prs", "--since", "24h", "--ready"]
    assert contract.read_command("prs", {}) == ["prs", "--since", "24h"]
    with pytest.raises(contract.InvalidRequest):
        contract.read_command("prs", {"ready": "eventually"})
