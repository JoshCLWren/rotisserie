"""`baste pause` and `baste resume`: a maintenance drain the owner can undo exactly."""

from __future__ import annotations

import argparse
import importlib
import io
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest

from rotisserie.factory_console import runtime
from rotisserie.factory_console.commands.pause import cmd_pause, cmd_resume, show_pause
from rotisserie.factory_console.context import Context, UsageError
from rotisserie.factory_console.github import JSON, GitHub, GitHubError, GitHubNotFoundError
from rotisserie.factory_console.service import pause
from rotisserie.factory_console.tracker import Clock, Result
from rotisserie.factory_console.ui import Console, Prompt

REPO = "acme/widgets"
NOW = datetime(2026, 11, 25, 18, 0, tzinfo=UTC)
OWNER = "HTTP/2.0 200 OK\r\nX-Oauth-Scopes: repo, workflow\r\n\r\n" + '{"login": "owner"}'


@pytest.fixture(autouse=True)
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every pause also writes the factory store, so each test has one."""
    monkeypatch.setenv("FACTORY_STATE_SQLITE", str(tmp_path / "store.sqlite"))
    runtime.module("factory_turso_cursors")  # puts the runtime on the import path
    libsql = importlib.import_module("factory_libsql")
    core = importlib.import_module("factory_turso_core")
    core.use_store(None)
    libsql.ensure_schema(libsql.connect(), source="test")


@pytest.fixture
def no_store(store: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FACTORY_STATE_SQLITE")
    importlib.import_module("factory_turso_core").use_store(None)


class FakeGitHub(GitHub):
    def __init__(self, states: dict[str, str], *, scopes: str = OWNER) -> None:
        super().__init__(REPO)
        self.states = dict(states)
        self.ids = {name: index for index, name in enumerate(sorted(states), 1)}
        self.scopes = scopes
        self.variable: str | None = None
        self.variable_readable = True
        self.log: list[str] = []

    def gh(self, *args: str, stdin: str | None = None, allow_exit_one: bool = False) -> str:
        if args == ("api", "-i", "user"):
            return self.scopes
        if args[:2] == ("variable", "set"):
            self.variable = args[args.index("--body") + 1]
            self.log.append("variable set")
            return ""
        if args[:2] == ("variable", "delete"):
            self.variable = None
            self.log.append("variable delete")
            return ""
        raise AssertionError(args)

    def repo_api(self, path: str, **kwargs: object) -> JSON:
        method = str(kwargs.get("method", "GET"))
        if path.startswith("actions/workflows?"):
            return {
                "workflows": [
                    {"id": self.ids[name], "path": f".github/workflows/{name}", "state": state}
                    for name, state in self.states.items()
                ]
            }
        if path == f"actions/variables/{pause.VARIABLE}":
            if not self.variable_readable:
                raise GitHubError("Resource not accessible by integration")
            if self.variable is None:
                raise GitHubNotFoundError("no variable")
            return {"name": pause.VARIABLE, "value": self.variable}
        if method == "PUT":
            workflow_id = int(path.split("/")[2])
            name = next(key for key, value in self.ids.items() if value == workflow_id)
            verb = path.rsplit("/", 1)[-1]
            self.states[name] = "active" if verb == "enable" else "disabled_manually"
            self.log.append(f"{verb} {name}")
            return None
        raise AssertionError(path)


def context(github: FakeGitHub) -> tuple[Context, io.StringIO]:
    stream = io.StringIO()
    console = Console(stream, env={})
    return Context(cast(GitHub, github), console, Prompt(console), Clock(now=lambda: NOW), False), (
        stream
    )


def installed(**overrides: str) -> dict[str, str]:
    states = {name: "active" for name in pause.WORKFLOWS}
    states["factory-checkpoint-reconcile.yml"] = "disabled_manually"
    states["product-tests.yml"] = "active"
    states["deploy.yml"] = "active"
    return {**states, **overrides}


def test_pause_turns_off_only_active_factory_workflows_and_records_why() -> None:
    github = FakeGitHub(installed(**{"factory-status-pages.yml": "disabled_manually"}))
    ctx, stream = context(github)
    outcome = cmd_pause(ctx, argparse.Namespace(reason="store migration", yes=True))
    assert outcome.result == Result.COMPLETED
    assert github.log[0] == "variable set"
    assert {call for call in github.log[1:]} == {
        f"disable {name}" for name in pause.WORKFLOWS if name != "factory-status-pages.yml"
    }
    assert github.states["factory-checkpoint-reconcile.yml"] == "disabled_manually"
    recorded = json.loads(github.variable or "{}")
    assert recorded["reason"] == "store migration" and recorded["by"] == "owner"
    assert "factory-status-pages.yml" not in recorded["disabled"]
    text = stream.getvalue()
    assert "Turned off dispatcher" in text
    assert "factory-status-pages.yml was already off; resume leaves it off" in text


def test_resume_turns_on_exactly_what_pause_turned_off() -> None:
    github = FakeGitHub(installed(**{"factory-status-pages.yml": "disabled_manually"}))
    ctx, stream = context(github)
    cmd_pause(ctx, argparse.Namespace(reason="drain", yes=True))
    github.log.clear()
    outcome = cmd_resume(ctx, argparse.Namespace(yes=True))
    assert outcome.result == Result.COMPLETED
    assert github.states["factory-status-pages.yml"] == "disabled_manually"
    assert github.states["factory-checkpoint-reconcile.yml"] == "disabled_manually"
    assert github.states["fixed-model-factory-dispatch.yml"] == "active"
    assert github.log[-1] == "variable delete" and github.variable is None
    assert len(outcome.data["turned_on"]) == len(pause.WORKFLOWS) - 1  # type: ignore[arg-type]
    assert "Turned on label claim" in stream.getvalue()


def test_pause_without_the_owners_workflow_scope_fails_clearly() -> None:
    actions = "HTTP/2.0 200 OK\r\n\r\n" + '{"login": "github-actions[bot]"}'
    github = FakeGitHub(installed(), scopes=actions)
    ctx, _ = context(github)
    with pytest.raises(UsageError, match="workflow scope"):
        cmd_pause(ctx, argparse.Namespace(reason="x", yes=True))
    with pytest.raises(UsageError, match="gh auth refresh -s workflow"):
        cmd_resume(ctx, argparse.Namespace(yes=True))
    assert github.log == []


def test_status_shows_the_pause_reason_and_time() -> None:
    github = FakeGitHub(installed())
    github.variable = json.dumps({"since": "2026-11-25T15:00:00+00:00", "reason": "store work"})
    ctx, stream = context(github)
    data: dict[str, Any] = {}
    show_pause(ctx, data)
    assert data["paused"]["reason"] == "store work"
    assert "The factory is paused since " in stream.getvalue()
    assert ": store work" in stream.getvalue()


def test_a_token_that_cannot_read_variables_still_sees_the_pause() -> None:
    github = FakeGitHub(installed(**{"fixed-model-factory-dispatch.yml": "disabled_manually"}))
    github.variable_readable = False
    found = pause.state(cast(GitHub, github))
    assert found is not None and "dispatcher workflow is turned off" in str(found["reason"])
    github.states["fixed-model-factory-dispatch.yml"] = "active"
    assert pause.state(cast(GitHub, github)) is None


def test_no_pause_record_shows_nothing() -> None:
    github = FakeGitHub(installed())
    ctx, stream = context(github)
    data: dict[str, Any] = {}
    show_pause(ctx, data)
    assert data == {"paused": None} and stream.getvalue() == ""


@pytest.mark.parametrize(
    "record",
    [
        "not json",
        "[]",
        "{}",
        '{"since":"bad","reason":"work"}',
        '{"since":"2026-11-25T15:00:00+00:00","reason":"work","disabled":["deploy.yml"]}',
    ],
)
def test_status_reports_unknown_malformed_pause_record(record: str) -> None:
    github = FakeGitHub(installed())
    github.variable = record
    ctx, stream = context(github)
    data: dict[str, Any] = {}
    show_pause(ctx, data)
    assert data == {"paused": None, "pause_state": "unknown"}
    assert "pause state is unknown" in stream.getvalue()
    assert github.log == [] and github.variable == record


def test_status_reports_unknown_unreadable_record_with_active_dispatcher() -> None:
    github = FakeGitHub(installed())
    github.variable_readable = False
    ctx, stream = context(github)
    data: dict[str, Any] = {}
    show_pause(ctx, data)
    assert data == {"paused": None, "pause_state": "unknown"}
    assert "pause state is unknown" in stream.getvalue()
    assert github.log == []


def test_status_uses_disabled_dispatcher_when_pause_record_is_malformed() -> None:
    github = FakeGitHub(installed(**{"fixed-model-factory-dispatch.yml": "disabled_manually"}))
    github.variable = "not json"
    ctx, stream = context(github)
    data: dict[str, Any] = {}
    show_pause(ctx, data)
    assert data["paused"] is not None
    assert "dispatcher workflow is turned off" in data["paused"]["reason"]
    assert "paused" in stream.getvalue()
    assert github.log == [] and github.variable == "not json"


@pytest.mark.parametrize("payload", [{}, {"value": None}, {"value": 42}])
def test_status_does_not_fan_out_on_malformed_variable_envelope(
    payload: dict[str, Any],
) -> None:
    reads: list[str] = []

    class MalformedGitHub(FakeGitHub):
        def repo_api(self, path: str, **kwargs: object) -> JSON:
            reads.append(path)
            if path == f"actions/variables/{pause.VARIABLE}":
                return payload
            return super().repo_api(path, **kwargs)

    github = MalformedGitHub(installed())
    ctx, stream = context(github)
    data: dict[str, Any] = {}
    show_pause(ctx, data)
    assert data == {"paused": None, "pause_state": "unknown"}
    assert "pause state is unknown" in stream.getvalue()
    assert reads == [f"actions/variables/{pause.VARIABLE}"]
    assert github.log == []


def test_second_resume_and_resume_without_record_leave_disabled_workflows_off() -> None:
    github = FakeGitHub(installed(**{"factory-status-pages.yml": "disabled_manually"}))
    ctx, stream = context(github)
    assert cmd_resume(ctx, argparse.Namespace(yes=True)).result == Result.COMPLETED
    assert github.log == []
    assert github.states["factory-status-pages.yml"] == "disabled_manually"
    cmd_pause(ctx, argparse.Namespace(reason="maintenance", yes=True))
    cmd_resume(ctx, argparse.Namespace(yes=True))
    github.log.clear()
    assert cmd_resume(ctx, argparse.Namespace(yes=True)).result == Result.COMPLETED
    assert github.log == []
    assert github.states["factory-status-pages.yml"] == "disabled_manually"
    assert github.states["product-tests.yml"] == github.states["deploy.yml"] == "active"
    assert "all workflow settings were left unchanged" in stream.getvalue()


@pytest.mark.parametrize("record", ["not json", "[]", "{}", '{"disabled":["deploy.yml"]}'])
def test_bad_restore_record_refuses_any_workflow_mutation(record: str) -> None:
    github = FakeGitHub(installed())
    github.variable = record
    ctx, _ = context(github)
    with pytest.raises(UsageError, match="FACTORY_PAUSED"):
        cmd_pause(ctx, argparse.Namespace(reason="maintenance", yes=True))
    with pytest.raises(UsageError, match="FACTORY_PAUSED"):
        cmd_resume(ctx, argparse.Namespace(yes=True))
    assert github.log == []
    assert github.variable == record


@pytest.mark.parametrize(
    "metadata",
    [
        {},
        {"since": NOW.isoformat(), "reason": ""},
        {"since": NOW.isoformat(), "by": "owner"},
        {"by": "owner", "reason": ""},
        {"since": "not a date", "by": "owner", "reason": ""},
        {"since": "2026-11-25T18:00:00", "by": "owner", "reason": ""},
        {"since": 123, "by": "owner", "reason": ""},
        {"since": NOW.isoformat(), "by": "", "reason": ""},
        {"since": NOW.isoformat(), "by": "  ", "reason": ""},
        {"since": NOW.isoformat(), "by": 42, "reason": ""},
        {"since": NOW.isoformat(), "by": "owner", "reason": None},
    ],
)
def test_allowlisted_incomplete_restore_receipt_is_not_authority(
    metadata: dict[str, object],
) -> None:
    target = "fixed-model-factory-dispatch.yml"
    github = FakeGitHub(installed(**{target: "disabled_manually"}))
    record = json.dumps({"disabled": [target], **metadata})
    github.variable = record
    before = dict(github.states)
    ctx, _ = context(github)
    with pytest.raises(UsageError, match="FACTORY_PAUSED"):
        cmd_resume(ctx, argparse.Namespace(yes=True))
    with pytest.raises(UsageError, match="FACTORY_PAUSED"):
        cmd_pause(ctx, argparse.Namespace(reason="maintenance", yes=True))
    assert github.log == [] and github.states == before
    assert github.variable == record


def test_canonical_pause_with_blank_reason_restores_only_its_receipt() -> None:
    off = "factory-status-pages.yml"
    github = FakeGitHub(installed(**{off: "disabled_manually"}))
    ctx, _ = context(github)
    cmd_pause(ctx, argparse.Namespace(reason="", yes=True))
    recorded = json.loads(github.variable or "{}")
    assert recorded["since"] == NOW.isoformat()
    assert recorded["by"] == "owner" and recorded["reason"] == ""
    github.log.clear()
    cmd_resume(ctx, argparse.Namespace(yes=True))
    assert set(github.log) == {
        *(f"enable {name}" for name in pause.WORKFLOWS if name != off),
        "variable delete",
    }
    assert github.states[off] == "disabled_manually" and github.variable is None


def test_pause_cannot_write_a_receipt_without_an_operator() -> None:
    invalid_login = "HTTP/2.0 200 OK\r\nX-Oauth-Scopes: repo, workflow\r\n\r\n{}"
    github = FakeGitHub(installed(), scopes=invalid_login)
    ctx, _ = context(github)
    with pytest.raises(UsageError, match="FACTORY_PAUSED"):
        cmd_pause(ctx, argparse.Namespace(reason="", yes=True))
    assert github.log == [] and github.variable is None


def test_unreadable_restore_record_refuses_both_operations() -> None:
    github = FakeGitHub(installed())
    github.variable_readable = False
    ctx, _ = context(github)
    with pytest.raises(UsageError, match="Cannot read FACTORY_PAUSED"):
        cmd_pause(ctx, argparse.Namespace(reason="maintenance", yes=True))
    with pytest.raises(UsageError, match="Cannot read FACTORY_PAUSED"):
        cmd_resume(ctx, argparse.Namespace(yes=True))
    assert github.log == []


@pytest.mark.parametrize("state", ["active", "disabled_manually"])
def test_event_driven_board_caller_pauses_and_restores_only_if_active(state: str) -> None:
    board = "rotisserie-board.yml"
    github = FakeGitHub({board: state, "product-tests.yml": "active", "deploy.yml": "active"})
    result = pause.pause(github, reason="drain", now=NOW)
    assert result["status"] == "paused"
    assert github.states[board] == "disabled_manually"
    assert result["disabled"] == ([board] if state == "active" else [])
    assert (f"disable {board}" in github.log) == (state == "active")
    pause.resume(github)
    assert github.states[board] == state
    assert (f"enable {board}" in github.log) == (state == "active")
    assert all(github.states[name] == "active" for name in ("product-tests.yml", "deploy.yml"))
    assert not any("product-tests.yml" in call or "deploy.yml" in call for call in github.log)


def test_pause_and_resume_reach_jobs_on_this_computer() -> None:
    cursors = runtime.module("factory_turso_cursors")
    ctx, stream = context(FakeGitHub(installed()))
    cmd_pause(ctx, argparse.Namespace(reason="free the runners", yes=True))
    assert cursors.paused(REPO)["reason"] == "free the runners"
    assert cursors.paused("acme/other") is None
    cmd_resume(ctx, argparse.Namespace(yes=True))
    assert cursors.paused(REPO) is None
    assert "store was not updated" not in stream.getvalue()


@pytest.mark.usefixtures("no_store")
def test_a_pause_the_store_did_not_get_changes_nothing() -> None:
    github = FakeGitHub(installed())
    ctx, stream = context(github)
    outcome = cmd_pause(ctx, argparse.Namespace(reason="", yes=True))
    assert outcome.result == Result.FAILED and outcome.data["status"] == "failed"
    assert "The factory store was not updated" in stream.getvalue()
    assert github.variable is None
    assert github.states == installed()


def test_a_resume_the_store_did_not_get_can_run_again(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    core = importlib.import_module("factory_turso_core")
    github = FakeGitHub(installed())
    ctx, _ = context(github)
    assert cmd_pause(ctx, argparse.Namespace(reason="", yes=True)).result == Result.COMPLETED
    monkeypatch.delenv("FACTORY_STATE_SQLITE")
    core.use_store(None)
    failed = cmd_resume(ctx, argparse.Namespace(yes=True))
    assert failed.result == Result.FAILED and github.variable
    monkeypatch.setenv("FACTORY_STATE_SQLITE", str(tmp_path / "store.sqlite"))
    core.use_store(None)
    assert cmd_resume(ctx, argparse.Namespace(yes=True)).result == Result.COMPLETED
    assert not github.variable
