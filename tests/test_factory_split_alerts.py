"""Alert only for an old trusted accepted handoff with a proven missing plan."""

from __future__ import annotations

import argparse
import io
import sqlite3
from datetime import UTC, datetime, timedelta
from typing import cast

import pytest

from rotisserie.factory_console import runtime
from rotisserie.factory_console.commands.alerts import EXIT_ALERT, cmd_alerts
from rotisserie.factory_console.context import Context
from rotisserie.factory_console.github import GitHub, Obj
from rotisserie.factory_console.service import (
    alerts,
    failures,
    split_alerts,
    startup_failures,
    turning,
)
from rotisserie.factory_console.tracker import Clock
from rotisserie.factory_console.ui import Console, Prompt

NOW = datetime(2026, 12, 23, 5, 0, tzinfo=UTC)
BOT: Obj = {"login": "github-actions[bot]", "type": "Bot"}
PARENT = 7582


def history(age: int = 60, *, trusted: bool = True, end: str = "handoff") -> list[Obj]:
    prefix = runtime.module("factory_split_plan").MARKER_PREFIX
    at = NOW - timedelta(minutes=age)
    claim = int(at.timestamp()) - 10
    release = int(at.timestamp())
    who: Obj = BOT if trusted else {"login": "not-controller", "type": "User"}
    return [
        {
            "user": who,
            "body": (
                f"<!-- {prefix}-factory-controller-claim-v1:issue-{PARENT}:7:{claim}"
                ":source=operator:action=split -->"
            ),
            "created_at": at.isoformat(),
        },
        {
            "user": who,
            "body": (
                f"<!-- {prefix}-factory-claim-released-v3:issue-{PARENT}:"
                f"opencode-free-model-factory-7:{release}:split-plan-{end} -->"
            ),
            "created_at": at.isoformat(),
        },
    ]


class Hub:
    repo = "o/r"

    def __init__(self, comments: list[Obj]) -> None:
        self.comments = comments
        self.paths: list[str] = []

    def repo_api(self, path: str) -> object:
        self.paths.append(path)
        if path.startswith("issues?labels="):
            return [{"number": PARENT}]
        if path.startswith(f"issues/{PARENT}/comments?"):
            return self.comments
        if path.startswith(("pulls?", "issues/comments?")):
            return []
        raise AssertionError(path)


class MemoryStore:
    def __init__(self, db: sqlite3.Connection) -> None:
        self.db = db
        self.calls = 0

    def read(self, sql: str, params: dict[str, object]) -> list[dict[str, object]]:
        self.calls += 1
        return [dict(row) for row in self.db.execute(sql, params)]


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> MemoryStore:
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.execute("CREATE TABLE factory_state_events (repo, event_type, origin, detail, event_id)")
    db.execute(
        "INSERT INTO factory_state_events VALUES (?, ?, ?, ?, ?)",
        (
            "other/repo",
            "factory_split",
            "github-actions",
            '{"kind":"plan"}',
            f"split:plan:{PARENT}",
        ),
    )
    memory = MemoryStore(db)
    libsql = runtime.module("factory_libsql")
    monkeypatch.setenv(libsql.URL_ENV, "https://example.invalid")
    monkeypatch.setattr(libsql, "connect", lambda: memory)
    return memory


def test_exact_boundary_missing_and_found_plan(store: MemoryStore) -> None:
    hub = Hub(history())
    [alert] = split_alerts.check(cast(GitHub, hub), NOW)
    assert alert.kind == "missing-split-plan"
    assert alert.key == f"split-plan:{PARENT}"
    assert len(hub.paths) == 3 and store.calls == 1
    store.db.execute(
        "INSERT INTO factory_state_events VALUES (?, ?, ?, ?, ?)",
        ("o/r", "factory_split", "github-actions", '{"kind":"plan"}', f"split:plan:{PARENT}"),
    )
    assert split_alerts.check(cast(GitHub, hub), NOW) == []
    assert store.calls == 2


@pytest.mark.parametrize("rows", [history(59), history(trusted=False), history(end="rejected")])
def test_no_alert_for_young_untrusted_or_rejected(rows: list[Obj], store: MemoryStore) -> None:
    assert split_alerts.check(cast(GitHub, Hub(rows)), NOW) == []
    assert store.calls == 0


def test_unavailable_store_is_not_missing_and_follow_keeps_prior_alert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    libsql = runtime.module("factory_libsql")
    monkeypatch.delenv(libsql.URL_ENV, raising=False)
    monkeypatch.delenv(libsql.FILE_ENV, raising=False)
    [unavailable] = split_alerts.check(cast(GitHub, Hub(history())), NOW)
    assert unavailable.kind == "check-unavailable"
    previous = alerts.Alert(f"split-plan:{PARENT}", "missing-split-plan", "missing")
    held = alerts.carry_over({previous.key: previous}, [unavailable])
    assert held == [unavailable, previous]
    assert alerts.changes({previous.key: previous}, held) == [("alert", unavailable)]


def test_truncated_comments_refuse_absence(store: MemoryStore) -> None:
    hub = Hub(history() * 50)
    [alert] = split_alerts.check(cast(GitHub, hub), NOW)
    assert alert.kind == "check-unavailable"
    assert store.calls == 0


def test_alerts_command_check_includes_missing_split_plan(
    store: MemoryStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Verdict:
        def to_dict(self) -> dict[str, object]:
            return {"verdict": "turning"}

    monkeypatch.setattr(failures, "worker_failures", lambda *_a, **_kw: [])
    monkeypatch.setattr(turning, "gather", lambda *_a, **_kw: object())
    monkeypatch.setattr(turning, "assess", lambda *_a, **_kw: Verdict())
    monkeypatch.setattr(startup_failures, "check", lambda *_a: [])
    hub = Hub(history())
    stream = io.StringIO()
    console = Console(stream, env={})
    result = cmd_alerts(
        Context(cast(GitHub, hub), console, Prompt(console), Clock(now=lambda: NOW), False),
        argparse.Namespace(follow=None),
    )
    assert result.exit_code == EXIT_ALERT
    assert "accepted a split plan at least 1h ago" in stream.getvalue()
    assert result.data == {
        "alerts": [
            {
                "key": f"split-plan:{PARENT}",
                "kind": "missing-split-plan",
                "text": (
                    f"#{PARENT} accepted a split plan at least 1h ago; no trusted plan is stored"
                ),
            }
        ]
    }
    assert store.calls == 1


def test_lost_store_ack_and_non_authoritative_events(store: MemoryStore) -> None:
    prefix = runtime.module("factory_split_plan").MARKER_PREFIX
    handoff = int((NOW - timedelta(hours=1)).timestamp())
    rows = history() + [
        {
            "user": BOT,
            "body": (
                f"<!-- {prefix}-factory-split-store-failed-v1:issue-{PARENT}:worker-7:"
                f"claim-{handoff - 10}:handoff-{handoff}:run-123 -->"
            ),
            "created_at": NOW.isoformat(),
        }
    ]
    args = ("o/r", "factory_split", "untrusted", '{"kind":"plan"}', f"split:plan:{PARENT}")
    store.db.execute("INSERT INTO factory_state_events VALUES (?, ?, ?, ?, ?)", args)
    [alert] = split_alerts.check(cast(GitHub, Hub(rows)), NOW)
    assert alert.kind == "missing-split-plan"
    store.db.execute("UPDATE factory_state_events SET origin = 'github-actions' WHERE repo='o/r'")
    assert split_alerts.check(cast(GitHub, Hub(rows)), NOW) == []


def test_replayed_old_rejection_does_not_hide_new_accepted_plan(store: MemoryStore) -> None:
    old_claim, old_release = history(120, end="rejected")
    new_claim, new_release = history(60)
    hub = Hub([old_claim, old_release, new_claim, old_release, new_release])
    [alert] = split_alerts.check(cast(GitHub, hub), NOW)
    assert alert.kind == "missing-split-plan"
    assert store.calls == 1


def test_intervening_non_split_claim_retires_old_open_claim(store: MemoryStore) -> None:
    old_claim, _ = history(120)
    intervening_claim, _ = history(90)
    assert isinstance(intervening_claim["body"], str)
    intervening_claim["body"] = intervening_claim["body"].replace(
        "action=split", "action=implement"
    )
    new_claim, new_release = history(60)
    hub = Hub([old_claim, intervening_claim, new_claim, new_release])
    [alert] = split_alerts.check(cast(GitHub, hub), NOW)
    assert alert.kind == "missing-split-plan"
    assert store.calls == 1
