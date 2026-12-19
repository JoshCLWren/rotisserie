"""``baste stats`` renders the published snapshot without starting a workflow.

The published snapshot already carries every window's counts. A passive report
must not dispatch the label claim workflow (and wait up to its 900s limit) just
to read current cooldowns; this file pins that behaviour and the window
aggregation it feeds.
"""

from __future__ import annotations

import base64
import io
import json
from datetime import UTC, datetime
from typing import Any

import pytest

from rotisserie import cli
from rotisserie.factory_console import commands
from rotisserie.factory_console.github import GitHub
from rotisserie.factory_console.tracker import Clock

REPO = "acme/widgets"


class Snapshot:
    """Only the published snapshot is readable; any other request is a bug."""

    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload
        self.calls: list[str] = []

    def repo_api(self, route: str, **_kwargs: object) -> Any:
        self.calls.append(route)
        if route.startswith("contents/factory-stats.json"):
            return {"content": base64.b64encode(json.dumps(self.payload).encode()).decode()}
        raise AssertionError(f"unexpected GitHub read: {route}")


def snapshot() -> dict[str, Any]:
    return {
        "generated_at": "2026-12-13T12:00:00Z",
        "providers": [],
        "models": [
            {
                "source": "opencode-free",
                "model": "m-one",
                "health": {"status": "healthy"},
                "windows": {
                    "24h": {"runs": 5, "delivered": 2, "failed": 1},
                    "7d": {
                        "runs": 30,
                        "delivered": 10,
                        "failed": 3,
                        "kinds": {
                            "implement": {"runs": 20, "delivered": 10},
                            "review": {"runs": 10, "completed": 6},
                        },
                    },
                },
            },
            {
                "source": "opencode-free",
                "model": "m-two",
                "health": {"status": "healthy"},
                "windows": {
                    "24h": {"runs": 1, "delivered": 1, "failed": 0},
                    "7d": {"runs": 4, "delivered": 3, "failed": 1},
                },
            },
        ],
    }


def _cli(hub: Snapshot, argv: list[str]) -> tuple[int, str]:
    out = io.StringIO()
    code = commands.main(
        cli.parser().parse_args(["factory", "--repo", REPO, *argv]),
        env={"TERM": "dumb"},
        stdout=out,
        stdin=io.StringIO(),
        clock=Clock(now=lambda: datetime(2026, 12, 13, 13, 0, tzinfo=UTC), sleep=lambda _: None),
        executable="sh",
    )
    return code, out.getvalue()


@pytest.fixture(autouse=True)
def no_store(monkeypatch: pytest.MonkeyPatch) -> None:
    """A direct read has no store here, and must not fall back to a dispatch."""
    monkeypatch.delenv("FACTORY_TURSO_URL", raising=False)
    monkeypatch.delenv("FACTORY_STATE_SQLITE", raising=False)


def test_stats_24h_aggregates_only_the_24h_window_from_the_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hub = Snapshot(snapshot())
    monkeypatch.setattr(GitHub, "repo_api", lambda _self, route, **kw: hub.repo_api(route, **kw))
    code, text = _cli(hub, ["--json", "stats", "--window", "24h"])
    data = json.loads(text.strip().splitlines()[-1])
    assert code == 0
    assert data["window"] == "24h"
    rows = {row["model"]: row for row in data["models"]}
    assert rows["m-one"]["runs"] == 5
    assert rows["m-one"]["delivered"] == 2
    assert rows["m-one"]["failed"] == 1
    assert rows["m-two"]["runs"] == 1


def test_stats_reads_one_snapshot_and_never_dispatches_a_workflow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hub = Snapshot(snapshot())
    monkeypatch.setattr(GitHub, "repo_api", lambda _self, route, **kw: hub.repo_api(route, **kw))
    monkeypatch.setattr(
        GitHub,
        "workflow_run",
        lambda *_a, **_k: pytest.fail("stats started a workflow"),
    )
    code, text = _cli(hub, ["--json", "stats", "--window", "24h"])
    data = json.loads(text.strip().splitlines()[-1])
    assert code == 0
    assert [call for call in hub.calls if call.startswith("actions/")] == []
    assert hub.calls == ["contents/factory-stats.json?ref=factory-status-live"]
    assert data["health_source"] == "unavailable"


def test_stats_7d_keeps_its_own_window_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    hub = Snapshot(snapshot())
    monkeypatch.setattr(GitHub, "repo_api", lambda _self, route, **kw: hub.repo_api(route, **kw))
    code, text = _cli(hub, ["--json", "stats", "--window", "7d"])
    data = json.loads(text.strip().splitlines()[-1])
    rows = {row["model"]: row for row in data["models"]}
    assert code == 0
    assert rows["m-one"]["runs"] == 30
    assert rows["m-one"]["delivered"] == 10


def test_stats_json_adds_efficiency_without_changing_existing_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hub = Snapshot(snapshot())
    monkeypatch.setattr(GitHub, "repo_api", lambda _self, route, **kw: hub.repo_api(route, **kw))
    code, text = _cli(hub, ["--json", "stats", "--window", "7d"])
    data = json.loads(text.strip().splitlines()[-1])
    assert code == 0
    for key in ("window", "generated_at", "models", "health_source", "health_observed_at"):
        assert key in data
    found = data["efficiency"]
    assert found["historical"] is True
    assert found["guards"] == {"workhorse_min_runs": 20, "action_min_attempts": 10}
    implementer = found["headline"]["implementer"]
    assert (implementer["model"], implementer["succeeded"], implementer["attempts"]) == (
        "m-one",
        10,
        20,
    )
    reviewer = found["headline"]["reviewer"]
    assert (reviewer["succeeded"], reviewer["attempts"]) == (6, 10)
    assert found["headline"]["workhorse"]["attempts"] == 30
    rows = {row["model"]: row for row in found["models"]}
    assert rows["m-one"]["pr_yield"] == 10 / 30
    assert rows["m-one"]["finish_rate"] == 27 / 30
