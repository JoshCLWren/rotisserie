"""``baste status`` reports the actual runtime pair, not just the slot source."""

from __future__ import annotations

import base64
import json

import pytest
from test_factory_console import (  # type: ignore[import-not-found]  # noqa: F401
    WORKER,
    FakeGitHub,
    fake,
    invoke,
)


def _labels(*names: str) -> list[dict[str, str]]:
    return [{"name": name} for name in names]


def _open_items(fake_github: FakeGitHub, rows: list[dict[str, object]]) -> None:
    fake_github.routes[r"issues\?state=open&per_page=100&page=1&"] = rows


def _working(out: str) -> dict[str, dict[str, object]]:
    return {item["ref"]: item for item in json.loads(out)["working"]}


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


def test_status_labels_a_local_claim_from_its_via_label(
    request: pytest.FixtureRequest,
) -> None:
    fake_github: FakeGitHub = request.getfixturevalue("fake")
    _open_items(
        fake_github,
        [
            {
                "number": 7017,
                "title": "Local session pull request",
                "pull_request": {},
                "labels": _labels(
                    "factory",
                    "factory:local",
                    "factory:review",
                    "factory:unowned",
                    "via:local/muse-ember-1.1",
                ),
            }
        ],
    )
    code, out = invoke(["status"])
    assert code == 0
    assert "Working now (1)" in out
    assert "Local" in out
    assert "muse-ember-1.1" in out
    assert "source not in the current slot map" not in out
    assert "local or unknown" not in out
    code, out = invoke(["--json", "status"])
    assert code == 0
    entry = _working(out)["pr:7017"]
    assert entry["provider"] == "Local"
    assert entry["model"] == "muse-ember-1.1"
    assert entry["worker"] == "local"
    code, report = invoke(["report", "--since", "1h"])
    assert code == 0
    assert "1 item(s) being worked on now" in report


def test_status_labels_a_local_claim_without_a_via_label(
    request: pytest.FixtureRequest,
) -> None:
    fake_github: FakeGitHub = request.getfixturevalue("fake")
    _open_items(
        fake_github,
        [
            {
                "number": 7018,
                "title": "Local claim without a model label",
                "labels": _labels("factory", "factory:local"),
            }
        ],
    )
    code, out = invoke(["--json", "status"])
    assert code == 0
    entry = _working(out)["issue:7018"]
    assert entry["provider"] == "Local"
    assert entry["model"] is None


def test_status_derives_provider_and_model_from_a_via_label(
    request: pytest.FixtureRequest,
) -> None:
    fake_github: FakeGitHub = request.getfixturevalue("fake")
    _open_items(
        fake_github,
        [
            {
                "number": 42,
                "title": "Unslotted worker with a via label",
                "labels": _labels("factory", "factory:4242424242424", "via:nvidia/via-model-1"),
            }
        ],
    )
    code, out = invoke(["--json", "status"])
    assert code == 0
    entry = _working(out)["issue:42"]
    assert entry["provider"] == "NVIDIA published API models"
    assert entry["model"] == "via-model-1"


def test_status_keeps_the_slot_wording_when_nothing_resolves(
    request: pytest.FixtureRequest,
) -> None:
    fake_github: FakeGitHub = request.getfixturevalue("fake")
    _open_items(
        fake_github,
        [
            {
                "number": 43,
                "title": "Unslotted worker without a via label",
                "labels": _labels("factory", "factory:4242424242424"),
            }
        ],
    )
    code, out = invoke(["--json", "status"])
    assert code == 0
    entry = _working(out)["issue:43"]
    assert entry["provider"] == "worker 4242424242424 (source not in the current slot map)"
    assert entry["model"] is None


def test_status_prefers_the_slot_and_run_over_the_via_label(
    request: pytest.FixtureRequest,
) -> None:
    fake_github: FakeGitHub = request.getfixturevalue("fake")
    _open_items(
        fake_github,
        [
            {
                "number": 44,
                "title": "Slotted worker with a stale via label",
                "labels": _labels("factory", f"factory:{WORKER}", "via:nvidia/via-model-1"),
            }
        ],
    )
    fake_github.routes[r"free-model-factory-entry.yml/runs\?status=in_progress"] = {
        "workflow_runs": [
            {"id": 44, "display_title": f"Factory {WORKER} · slot-run-model · fixed-model entry"},
        ]
    }
    code, out = invoke(["--json", "status"])
    assert code == 0
    entry = _working(out)["issue:44"]
    assert entry["provider"] == "OpenCode Go"
    assert entry["model"] == "slot-run-model"
