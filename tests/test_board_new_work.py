"""Issues the board offers to outside agents while the factory's own workers are busy."""

from __future__ import annotations

from test_factory_board import build, labelled, snapshot  # type: ignore[import-not-found]

from rotisserie.factory_console.service import board_publish, queue_gates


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
