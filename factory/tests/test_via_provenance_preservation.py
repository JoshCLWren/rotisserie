"""Author via: provenance survives every transition; actor via is only added."""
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


def test_author_via_survives_review_and_ready_transitions(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _run(monkeypatch, ["via:chatgpt/gpt-6.2-astra"],
                 {"source": "opencode-free", "model": "beam-contributor"})
    assert (f"repos/{REPO}/issues/7/labels", "POST",
            {"labels": ["via:opencode-free/beam-contributor"]}) in calls
    assert not any(method == "DELETE" for _, method, _ in calls)


def test_normalization_does_not_rewrite_the_author_via(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _run(monkeypatch, ["via:local/subq-savant-1.4-free"],
                 {"source": "opencode-free", "model": "subq-savant-1.4-free"})
    assert not any(endpoint.endswith("/issues/7/labels") for endpoint, _, _ in calls)


def test_actor_via_coexists_with_the_author_via(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _run(monkeypatch, ["via:chatgpt/gpt-6.2-astra", "via:opencode-free/beam-contributor"],
                 {"source": "blockrun", "model": "laguna-xs-2.1"})
    assert (f"repos/{REPO}/issues/7/labels", "POST",
            {"labels": ["via:blockrun/laguna-xs-2.1"]}) in calls
    assert not any(method == "DELETE" for _, method, _ in calls)


def test_repair_takeover_adds_the_new_via_and_keeps_the_old(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _run(monkeypatch, ["via:local/subq-savant-1.4-free"],
                 {"source": "ai21", "model": "gpt-6.2-sol"})
    assert (f"repos/{REPO}/issues/7/labels", "POST", {"labels": ["via:ai21/gpt-6.2-sol"]}) in calls
    assert not any(method == "DELETE" for _, method, _ in calls)
