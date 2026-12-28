"""The board stops handing out new issues while too many changes are open."""

from __future__ import annotations

import pytest
from tests.board_support import Board


def test_open_changes_at_the_limit_stop_new_issues(
    board: Board, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(board.jobs, "FACTORY_PR_WIP_LIMIT", 2)
    board.issue(5, "factory")
    board.issue(6, "factory", "main-breakage")
    board.pr(8)
    assert (5, "implement") in board.todo()
    board.pr(9)
    assert board.todo() == [(6, "implement")], "only the broken-main repair still starts"
    board.pr(9, action="closed", state="closed")
    assert (5, "implement") in board.todo()


def test_a_claimed_issue_counts_before_its_change_opens(
    board: Board, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(board.jobs, "FACTORY_PR_WIP_LIMIT", 1)
    board.issue(5, "factory")
    board.issue(6, "factory")
    assert "Build this issue" in board.ask("dot-1")
    assert "Build this issue" not in board.ask("dot-2")
    assert "Build this issue" in board.get("/dot-1")[1], "the holder keeps its job"
