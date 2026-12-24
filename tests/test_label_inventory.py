"""A malformed open-item inventory must not authorize the label doctor (#742)."""

from __future__ import annotations

from typing import Any

import pytest
from test_factory_console import FakeGitHub, invoke  # type: ignore[import-not-found]

from rotisserie.factory_console.github import GitHub
from rotisserie.factory_console.service import (
    agent_holds,
    expired_claims,
    frontier,
    label_projection,
    labels,
)


def row(number: int = 1, **fields: Any) -> dict[str, Any]:
    return {
        "number": number,
        "state": "open",
        "body": None,
        "labels": [{"name": "factory"}, {"name": "factory:review"}],
        **fields,
    }


@pytest.mark.parametrize(
    "payload",
    [
        [],
        {"error": "invalid response"},
        [[row()], {"error": "second page failed"}],
        [[row()], [], [row(2)]],
        [[row()], ["not an issue"]],
        [[row()], [row()]],
        [[row()], [row(2, state="closed")]],
        [[row()], [row(2, body=[])]],
        [[row()], [{key: val for key, val in row(2).items() if key != "body"}]],
        [[row()], [row(2, labels=[{"name": "factory"}, {}])]],
        [[row()], [row(2, labels=[{"name": "factory"}, {"name": "factory"}])]],
        [[row()], [row(2, labels=None)]],
        [[row()], [row(True)]],
        [[row()], [row(2, pull_request=None)]],
    ],
    ids=[
        "no-pages",
        "not-pages",
        "malformed-later-page",
        "empty-intermediate-page",
        "malformed-later-row",
        "duplicate",
        "non-open",
        "invalid-body",
        "absent-body",
        "invalid-label",
        "duplicate-label",
        "absent-label-list",
        "boolean-number",
        "invalid-pr-marker",
    ],
)
@pytest.mark.parametrize(
    "command", [["--repair"], ["--backfill-stage"], ["--projection", "enforce"]]
)
def test_mutating_label_commands_refuse_incomplete_inventory(
    monkeypatch: pytest.MonkeyPatch, payload: Any, command: list[str]
) -> None:
    gh = FakeGitHub()
    gh.routes[r"/issues\?state=open&per_page=100$"] = payload
    monkeypatch.setattr(GitHub, "_run", lambda _self, args, **_kwargs: gh(_self, args))
    monkeypatch.setattr(frontier, "_active_leases", lambda *_args: ({}, ""))
    writes: list[str] = []

    def forbidden(*_args: Any, **_kwargs: Any) -> Any:
        writes.append("attempted mutation or planned from partial inventory")
        raise RuntimeError("test sentinel: unexpected phase")

    monkeypatch.setattr(agent_holds, "release", forbidden)
    monkeypatch.setattr(expired_claims, "release", forbidden)
    monkeypatch.setattr(label_projection, "_stage_store", forbidden)
    monkeypatch.setattr(label_projection, "_facts_from_store", forbidden)
    code, output = invoke(["labels", *command, "--json"])
    assert code == 4, output
    assert "open issue listing" in output, output
    assert writes == []
    assert not any("--method" in call or call[0] == "workflow" for call in gh.calls)


@pytest.mark.parametrize("payload, numbers", [([[]], []), ([[row(1)], [row(2)]], [1, 2])])
def test_complete_inventory_returns_empty_or_all_rows(
    monkeypatch: pytest.MonkeyPatch, payload: Any, numbers: list[int]
) -> None:
    gh = FakeGitHub()
    gh.routes[r"/issues\?state=open&per_page=100$"] = payload
    monkeypatch.setattr(GitHub, "_run", lambda _self, args, **_kwargs: gh(_self, args))
    assert [item["number"] for item in labels.open_items(GitHub("acme/widgets"))] == numbers
