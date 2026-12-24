"""The board reads eligible issues' dependency edges once, without admitting unknowns."""

import json
import re
from threading import Barrier
from typing import Any

import pytest
from test_factory_console import (  # type: ignore[import-not-found]
    FakeGitHub,
    fake,
    invoke,
    open_issue,
    why_routes,
)

from rotisserie.domain.job_needs import PathIndex
from rotisserie.factory_console.github import GitHub
from rotisserie.factory_console.service import board, board_needs, pr_ready

__all__ = ["fake"]


@pytest.mark.parametrize("count", [1, 56])
def test_queue_reads_all_candidate_dependencies_in_one_call(fake: FakeGitHub, count: int) -> None:
    why_routes(fake, [open_issue(n, "factory:unowned") for n in range(1, count + 1)])
    code, out = invoke(["--json", "why"])
    assert code == 0, out
    assert set(json.loads(out)["ready"]) == set(range(1, count + 1))
    calls = [a for a in fake.calls if "graphql" in a and "blockedBy" in str(a)]
    assert len(calls) == 1
    assert set(map(int, re.findall(r"issue\(number: (\d+)\)", str(calls[0])))) == set(
        range(1, count + 1)
    )
    assert not any("dependencies/blocked_by" in str(a) for a in fake.calls)


def test_board_overlaps_all_five_independent_read_chains(monkeypatch: pytest.MonkeyPatch) -> None:
    barrier = Barrier(5, timeout=5)

    def nodes(github: GitHub, connection: str, fields: str) -> list[Any]:
        if connection == "pullRequests":
            # Completion depends on this listing, but not on the other reads.
            return []
        barrier.wait()
        return []

    def complete_files(github: GitHub, pulls: list[Any]) -> list[Any]:
        barrier.wait()
        return pulls

    def readiness(*args: Any) -> pr_ready.ReadyReport:
        barrier.wait()
        return pr_ready.ReadyReport(pulls=())

    def deploy(*args: Any) -> str:
        barrier.wait()
        return "green"

    def policy(*args: Any) -> board_needs.Policy:
        barrier.wait()
        return board_needs.Policy("tree", PathIndex([]), ())

    monkeypatch.setattr(board, "_open_nodes", nodes)
    monkeypatch.setattr(board_needs, "complete_pull_files", complete_files)
    monkeypatch.setattr(pr_ready, "read", readiness)
    monkeypatch.setattr(board, "deploy_state", deploy)
    monkeypatch.setattr(board_needs, "read", policy)
    gh = GitHub("acme/widgets")
    result = board.read(gh, {"generated_at": "2026-01-01T00:00:00Z"})
    assert result["deploy"] == "green"
    assert result["needs_tree_sha"] == "tree"


def test_why_reports_a_live_github_dependency_blocker(fake: FakeGitHub) -> None:
    why_routes(
        fake,
        [open_issue(41, "factory:unowned")],
        blockers={41: [{"number": 99, "state": "open"}, {"number": 98, "state": "closed"}]},
    )
    code, out = invoke(["why", "issue:41"])
    assert code == 0, out
    assert "GitHub lists open blocking issues: #99." in out
    assert "#98" not in out


@pytest.mark.parametrize(
    "answer",
    [
        None,
        {},
        {"nodes": [], "pageInfo": {"hasNextPage": True}},
        {"nodes": [None], "pageInfo": {"hasNextPage": False}},
        {"nodes": [{"number": 2, "state": "MISSING"}], "pageInfo": {"hasNextPage": False}},
    ],
)
def test_unverified_blockers_are_not_admitted(fake: FakeGitHub, answer: Any) -> None:
    why_routes(fake, [open_issue(41, "factory:unowned")])
    fake.routes["graphql"] = {"data": {"repository": {"i41": {"blockedBy": answer}}}}
    code, out = invoke(["--json", "why"])
    assert code == 0, out
    data = json.loads(out)
    assert data["ready"] == []
    assert sum(data["not_starting"].values()) == 1


def test_sweep_preserves_open_and_closed_dependency_semantics(fake: FakeGitHub) -> None:
    why_routes(
        fake,
        [open_issue(2), open_issue(3)],
        blockers={
            2: [{"state": "open", "number": 71}],
            3: [{"state": "closed", "number": 72}],
        },
    )
    code, out = invoke(["--json", "why"])
    assert code == 0, out
    assert json.loads(out)["ready"] == [3]


def test_why_says_an_unblocked_issue_can_start_now(fake: FakeGitHub) -> None:
    why_routes(fake, [open_issue(41, "factory:unowned", title="Fix the importer")])
    code, out = invoke(["why", "issue:41"])
    assert code == 0
    assert "#41  Fix the importer" in out
    assert "Eligible now" in out
    assert "prioritize issue:41" in out


def test_whole_direct_board_read_count_is_constant_within_a_listing_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Beyond a page the GitHub listing necessarily costs another read. What should
    # never grow with the number of eligible candidates is one REST call per issue.
    def run(count: int) -> int:
        gh = FakeGitHub()
        rows = [open_issue(n, "factory:unowned") for n in range(1, count + 1)]
        why_routes(gh, rows)
        requests: list[tuple[str, ...]] = []

        def read(client: GitHub, args: Any, **kwargs: Any) -> str:
            requests.append(tuple(args))
            if "repos/acme/widgets/git/trees/HEAD?recursive=1" in args:
                return json.dumps({"sha": "tree", "truncated": False, "tree": []})
            query = next((a for a in args if a.startswith("query=")), "")
            for key in ("pullRequests", "issues"):
                if f"{key}(first:" in query:
                    connection = {
                        "nodes": rows if key == "issues" else [],
                        "pageInfo": {"hasNextPage": False},
                    }
                    return json.dumps({"data": {"repository": {key: connection}}})
            return str(gh(client, args, stdin=kwargs.get("stdin")))

        monkeypatch.setattr(GitHub, "_run", read)
        code, out = invoke(["board", "--via", "direct", "--json"])
        assert code == 0, out
        assert "queue" in json.loads(out)
        assert sum("blockedBy(" in str(call) for call in requests) == 1
        assert not any("dependencies/blocked_by" in str(call) for call in requests)
        return len(requests)

    assert run(1) == run(40)
