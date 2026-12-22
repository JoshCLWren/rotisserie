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

from rotisserie.factory_console.github import GitHub
from rotisserie.factory_console.service import board, pr_ready

__all__ = ["fake"]


@pytest.mark.parametrize("count", [1, 56])
def test_queue_reads_all_candidate_dependencies_in_one_call(fake: FakeGitHub, count: int) -> None:
    why_routes(fake, [open_issue(n, "factory:unowned") for n in range(1, count + 1)])
    fake.routes["graphql"] = {
        "data": {
            "repository": {
                f"i{n}": {"blockedBy": {"nodes": [], "pageInfo": {"hasNextPage": False}}}
                for n in range(1, count + 1)
            }
        }
    }

    code, out = invoke(["--json", "why"])
    assert code == 0
    assert set(json.loads(out)["ready"]) == set(range(1, count + 1))
    calls = [a for a in fake.calls if "graphql" in a and "blockedBy" in str(a)]
    assert len(calls) == 1
    assert set(map(int, re.findall(r"issue\(number: (\d+)\)", str(calls[0])))) == set(
        range(1, count + 1)
    )
    assert not any("dependencies/blocked_by" in str(a) for a in fake.calls)


def test_board_starts_all_four_independent_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    barrier = Barrier(4, timeout=5)

    def nodes(*args: Any) -> list[Any]:
        barrier.wait()
        return []

    def readiness(*args: Any) -> pr_ready.ReadyReport:
        barrier.wait()
        return pr_ready.ReadyReport(pulls=())

    def deploy(*args: Any) -> str:
        barrier.wait()
        return "green"

    monkeypatch.setattr(board, "_open_nodes", nodes)
    monkeypatch.setattr(pr_ready, "read", readiness)
    monkeypatch.setattr(board, "deploy_state", deploy)
    gh = GitHub("acme/widgets")
    assert board.read(gh, {})["deploy"] == "green"
