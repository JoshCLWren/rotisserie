"""``baste status`` reports the actual runtime pair, not just the slot source."""

from __future__ import annotations

import base64
import json

import pytest
from test_factory_console import (  # type: ignore[import-not-found]  # noqa: F401
    FakeGitHub,
    fake,
    invoke,
)


def test_status_uses_the_reported_runtime_pair_for_a_legacy_worker(
    request: pytest.FixtureRequest,
) -> None:
    fake_github: FakeGitHub = request.getfixturevalue("fake")
    legacy = "1099857538500"
    fake_github.routes[r"issues\?state=open&per_page=100&page=1&"] = [
        {"number": 31, "title": "Legacy identity", "labels": [{"name": f"factory:{legacy}"}]},
    ]
    fake_github.routes[r"free-model-factory-entry.yml/runs\?status=in_progress"] = {
        "workflow_runs": [
            {"id": 31, "display_title": f"Factory {legacy} · auto · fixed-model entry"},
        ]
    }
    snapshot = {
        "workers": [
            {
                "worker": legacy,
                "runtime_source": "opencode-free",
                "runtime_model": "subq-savant-1.4-free",
            },
        ]
    }
    fake_github.routes[r"contents/factory-status-snapshot.json"] = {
        "content": base64.b64encode(json.dumps(snapshot).encode()).decode(),
    }
    code, out = invoke(["status"])
    assert code == 0
    assert "OpenCode Go" in out
    assert "subq-savant-1.4-free" in out
    assert "local or unknown" not in out
