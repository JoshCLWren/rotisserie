"""``baste models availability``: direct probe wiring, GitHub bridge and display."""

from __future__ import annotations

import io
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import pytest

from rotisserie.factory_console import runtime
from rotisserie.factory_console.commands import availability as command
from rotisserie.factory_console.context import Context
from rotisserie.factory_console.github import GitHub
from rotisserie.factory_console.service import availability, bridge, sync
from rotisserie.factory_console.tracker import Clock
from rotisserie.factory_console.ui import Console, Prompt

REPO = "acme/widgets"
NOW = datetime(2026, 12, 13, 18, 0, tzinfo=UTC)


@dataclass
class Answer:
    source: str
    model: str

    def to_dict(self) -> dict[str, object]:
        return {
            "source": self.source,
            "model": self.model,
            "status": "limited",
            "available_after": "2026-12-13T20:11:53+00:00",
            "basis": "retry-after",
        }


class FakeRuntime:
    def __init__(self) -> None:
        self.calls: list[object] = []

    def targets(self, models, providers):  # type: ignore[no-untyped-def]
        self.calls.append(list(models))
        return [(item.partition("/")[0], item.partition("/")[2]) for item in models]

    def observe(self, pairs, *, env=None, opener=None, cache=None):  # type: ignore[no-untyped-def]
        self.calls.append(env)
        return [Answer(source, model) for source, model in pairs]

    def persist(self, repo, answers):  # type: ignore[no-untyped-def]
        self.calls.append((repo, list(answers)))
        return {"timed": len(answers), "unknown": 0, "available": 0, "rows": len(answers)}


def test_direct_probe_uses_the_runtime_and_reports_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    module = FakeRuntime()
    monkeypatch.setattr(runtime, "module", lambda name: module)
    monkeypatch.setattr(sync, "store_configured", lambda env=None: True)
    data = availability.probe_direct(REPO, ["opencode-go/subq-savant-1.4-free"])
    assert data["mode"] == "direct"
    assert data["models"][0]["basis"] == "retry-after"
    assert data["stored"]["timed"] == 1
    assert any(
        call == (REPO, [Answer("opencode-go", "subq-savant-1.4-free")]) for call in module.calls
    )


def test_direct_probe_does_not_require_a_store(monkeypatch: pytest.MonkeyPatch) -> None:
    module = FakeRuntime()
    monkeypatch.setattr(runtime, "module", lambda name: module)
    monkeypatch.setattr(sync, "store_configured", lambda env=None: False)
    data = availability.probe_direct(REPO, ["opencode-go/subq-savant-1.4-free"])
    assert data["stored"] == {}
    assert not any(isinstance(call, tuple) for call in module.calls)


def test_local_key_file_fills_a_missing_variable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = tmp_path / "go-key"
    key.write_text("local-key\n", encoding="utf-8")
    monkeypatch.setattr(availability, "KEY_FILES", {"OPENCODE_API_KEY": key})
    assert availability.key_file_env({})["OPENCODE_API_KEY"] == "local-key"
    assert availability.key_file_env({"OPENCODE_API_KEY": "set"})["OPENCODE_API_KEY"] == "set"
    assert availability.key_file_env({"OPENCODE_ZEN_API_KEY": "zen"})["OPENCODE_API_KEY"] == "zen"


def test_github_probe_passes_the_models_and_reads_the_artifact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[str, dict[str, str], str]] = []

    def run(github, clock, workflow, inputs, **kwargs):  # type: ignore[no-untyped-def]
        seen.append((workflow, inputs, kwargs["artifact"]))
        return bridge.BridgeRun(workflow, 9, "https://example.invalid/9", "success", {"models": []})

    monkeypatch.setattr(bridge, "run", run)
    data = availability.probe_via_github(
        GitHub(REPO), Clock(now=lambda: NOW, sleep=lambda _: None), ["opencode-go/x"]
    )
    assert seen == [
        (
            "factory-model-availability.yml",
            {"models": "opencode-go/x"},
            "factory-model-availability",
        )
    ]
    assert data["mode"] == "github" and data["bridge"]["run_id"] == 9


def test_display_shows_relative_local_time_and_basis() -> None:
    stream = io.StringIO()
    console = Console(stream, env={"NO_COLOR": "1", "COLUMNS": "200"})
    context = Context(
        github=GitHub(REPO),
        console=console,
        prompt=Prompt(console, io.StringIO()),
        clock=Clock(now=lambda: NOW, sleep=lambda _: None),
        interactive=False,
    )
    data = {
        "models": [
            {
                "model": "opencode-go/subq-savant-1.4-free",
                "source": "opencode-free",
                "status": "limited",
                "available_after": "2026-12-13T20:11:53+00:00",
                "basis": "retry-after",
            }
        ]
    }
    command._show(context, data, NOW)
    text = stream.getvalue()
    assert "in 2h 11m" in text
    assert "retry-after" in text
