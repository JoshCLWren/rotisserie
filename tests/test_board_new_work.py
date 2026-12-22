"""Issues the board offers to outside agents while the factory's own workers are busy."""

from __future__ import annotations

import shlex
from pathlib import Path
from typing import Any

import pytest
from test_factory_board import (  # type: ignore[import-not-found]
    build,
    fake,
    labelled,
    scripted,
    snapshot,
)

from rotisserie import cli
from rotisserie.factory_console.service import board_publish, queue_gates

__all__ = ["fake", "scripted"]

WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/rotisserie-board.yml"


def test_work_that_only_waits_for_a_factory_worker_is_offered_as_new_work() -> None:
    full = f"{queue_gates.IMPLEMENT_FULL} (6 of 6, setting FACTORY_WIP_IMPLEMENT)."
    holds = [
        {"target": "issue:4", "reasons": [full]},
        {"target": "issue:5", "reasons": [full]},
        {"target": "issue:6", "reasons": [full, "blocked by open #4"]},
        {"target": "issue:7", "reasons": [full]},
    ]
    issues = [
        labelled(4, title="Slow page", body="See frontend/src/a.tsx and b.sql"),
        labelled(5, "ralph-priority:critical", title="Outage", body=""),
        labelled(6, title="Later", body=""),
        labelled(7, "agent:dot-abcd", title="Taken", body=""),
    ]

    data = build(snapshot(holds=holds), issues=issues)

    assert [row["number"] for row in data["new_work"]] == [5, 4]
    assert data["new_work"][1]["needs"] == ["PostgreSQL", "Node"]
    assert build(snapshot(holds=holds, store=False), issues=issues)["new_work"] == []
    body = board_publish.render_markdown(data)
    assert "## New work (2)" in body and "/claim " in body


def test_new_work_is_trimmed_from_the_end_and_never_dropped_whole() -> None:
    full = f"{queue_gates.IMPLEMENT_FULL} (6 of 6)."
    numbers = range(1, 301)
    data = build(
        snapshot(holds=[{"target": f"issue:{n}", "reasons": [full]} for n in numbers]),
        issues=[labelled(n, title="A long issue title " * 8, body="") for n in numbers],
    )

    body = board_publish.render_markdown(data)

    assert len(body) <= board_publish.DISCUSSION_BODY_LIMIT
    assert "[issue:1]" in body and "[issue:300]" not in body and "of 300 new work rows" in body


def test_the_board_job_runs_a_command_that_publishes(
    scripted: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = scripted()
    script = WORKFLOW.read_text(encoding="utf-8").replace("\\\n", " ")
    line = next(row for row in script.splitlines() if "uv tool run" in row)
    values = {"$GITHUB_REPOSITORY": "acme/widgets", "$DISCUSSION": "12"}
    words = [values.get(word, word) for word in shlex.split(line)]

    assert cli.main(words[words.index("rotisserie") + 1 :]) == 0
    assert len(sent) == 1
