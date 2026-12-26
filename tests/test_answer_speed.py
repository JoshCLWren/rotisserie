"""``baste answer`` stays fast: one lookup per old command, no label repair."""

from __future__ import annotations

from typing import Any

import pytest
from test_answer_claims import (  # type: ignore[import-not-found]
    NOW,
    LocalGitHub,
    comment,
    waiting,
)
from test_label_claims import Neon, neon  # type: ignore[import-not-found]

from rotisserie.factory_console import runtime
from rotisserie.factory_console.service import answer, labelclaims

__all__ = ["neon"]


class Cursors:
    """The store's cursor rows, in memory."""

    def __init__(self) -> None:
        self.rows: dict[str, tuple[int, dict[str, Any]]] = {}

    def get(self, _repo: str, name: str) -> tuple[int, dict[str, Any]] | None:
        return self.rows.get(name)

    def advance(self, _repo: str, name: str, at: int, detail: dict[str, Any]) -> bool:
        self.rows[name] = (at, detail)
        return True


def lookups(github: LocalGitHub, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The reaction lists this pass and later ones ask GitHub for."""
    asked: list[str] = []
    read = github.repo_api

    def repo_api(route: str) -> Any:
        if route.startswith("issues/comments/"):
            asked.append(route.split("/")[2])
        return read(route)

    monkeypatch.setattr(github, "repo_api", repo_api)
    return asked


def test_an_answered_command_is_looked_up_only_once(monkeypatch: pytest.MonkeyPatch) -> None:
    cursors = Cursors()
    monkeypatch.setattr(runtime, "module", lambda _name: cursors)
    github = LocalGitHub(
        comment(1, "/claim dot-abcd"), comment(2, "/claim dot-efgh"), comment(3, "/claim dot-ijkl")
    )
    github.react(1, "sam")
    github.react(2, "stranger")
    asked = lookups(github, monkeypatch)

    assert waiting(github) == [2, 3]
    assert asked == ["1", "2"]

    asked.clear()
    assert waiting(github) == [2, 3]
    assert asked == ["2"]  # a stranger's mark proves nothing, so it is never remembered


def test_an_unreadable_store_only_costs_the_lookups(monkeypatch: pytest.MonkeyPatch) -> None:
    def unreadable(_name: str) -> Any:
        raise RuntimeError("no store")

    monkeypatch.setattr(runtime, "module", unreadable)
    github = LocalGitHub(comment(1, "/claim dot-abcd"), comment(2, "/claim dot-efgh"))
    github.react(1, "sam")
    assert waiting(github) == [2]
    assert waiting(github) == [2]


def test_a_label_repair_never_delays_the_next_claim(
    neon: Neon, monkeypatch: pytest.MonkeyPatch
) -> None:
    repairs: list[object] = []
    monkeypatch.setattr(labelclaims, "doctor_after", lambda *args: repairs.append(args))
    github = LocalGitHub(comment(1, "/claim dot-abcd"))

    assert [row["status"] for row in answer.answer(github, now=NOW)] == ["reserved"]

    assert repairs == []
    assert "agent:dot-abcd" in github.items[7]
