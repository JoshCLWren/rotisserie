"""One via: label names the last assigned provider/model; older ones are replaced."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "checkpoint_handoff", ROOT / ".github/scripts/factory_checkpoint_handoff.py",
)
assert SPEC and SPEC.loader
handoff = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(handoff)
REPO = "acme/widgets"


def _run(monkeypatch: pytest.MonkeyPatch, current: list[str], saved: dict) -> list[tuple]:
    calls: list[tuple] = []
    target = {"number": 7, "labels": [{"name": name} for name in current]}
    monkeypatch.setattr(handoff, "obj", lambda endpoint: target)
    monkeypatch.setattr(handoff, "api", lambda endpoint, method="GET", **fields:
                        calls.append((endpoint, method, fields)))
    handoff.mark_via(REPO, [target], saved)
    return calls


def _labels_put(calls: list[tuple]) -> list[str]:
    put = [fields["labels"] for endpoint, method, fields in calls
           if endpoint.endswith("/issues/7/labels") and method == "PUT"]
    assert len(put) == 1
    return put[0]


def test_later_assignment_replaces_the_earlier_via(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _run(monkeypatch, ["bug", "via:chatgpt/gpt-6.2-astra", "priority:high"],
                 {"source": "opencode-free", "model": "beam-contributor"})
    assert _labels_put(calls) == [
        "bug", "priority:high", "via:opencode-free/beam-contributor",
    ]


def test_same_model_on_another_route_updates_the_via(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _run(monkeypatch, ["via:local/subq-savant-1.4-free"],
                 {"source": "opencode-free", "model": "subq-savant-1.4-free"})
    assert _labels_put(calls) == ["via:opencode-free/subq-savant-1.4-free"]


def test_all_earlier_via_labels_are_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _run(monkeypatch, ["via:chatgpt/gpt-6.2-astra", "via:opencode-free/beam-contributor"],
                 {"source": "blockrun", "model": "laguna-xs-2.1"})
    assert _labels_put(calls) == ["via:blockrun/laguna-xs-2.1"]


def test_repair_takeover_replaces_the_via(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _run(monkeypatch, ["via:local/subq-savant-1.4-free"],
                 {"source": "ai21", "model": "gpt-6.2-sol"})
    assert _labels_put(calls) == ["via:ai21/gpt-6.2-sol"]


def test_unchanged_last_assigned_via_is_a_no_op(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _run(monkeypatch, ["bug", "via:opencode-free/beam-contributor"],
                 {"source": "opencode-free", "model": "beam-contributor"})
    assert not any(endpoint.endswith("/issues/7/labels") for endpoint, _, _ in calls)
