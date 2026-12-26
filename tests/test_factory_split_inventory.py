"""Split status distinguishes a trusted plan, its absence, and uncertain evidence."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime
from types import ModuleType, SimpleNamespace
from typing import cast

import pytest

from rotisserie.factory_console import runtime
from rotisserie.factory_console.github import JSON, GitHub, Obj
from rotisserie.factory_console.service import splits

SINCE = datetime(2026, 12, 23, tzinfo=UTC)
PARENT = 7582


def history(*, failed_write: bool = False) -> list[Obj]:
    return [{"fixture_end": "store-failed" if failed_write else "handoff"}]


@pytest.fixture(autouse=True)
def parsed_history(monkeypatch: pytest.MonkeyPatch) -> None:
    # The split parser has its own trust tests. Exercise the inventory using
    # its returned status and leave the SQL lookup and result display real.
    class ParsedHistory(ModuleType):
        MAX_DISPATCHES = 3
        handoffs = SimpleNamespace(issue_releases=lambda *_: [])

        @staticmethod
        def history(comments: list[Obj], releases: list[Obj], number: int) -> dict[str, object]:
            assert number == PARENT
            run: Obj = {"end": comments[0]["fixture_end"]}
            return {"requested_at": "", "requests": 0, "runs": [run], "done_at": "", "children": 0}

    module = ParsedHistory("parsed_split_history")
    original = runtime.module
    monkeypatch.setattr(
        runtime, "module", lambda name: module if name == "factory_split_plan" else original(name)
    )


class Hub:
    repo = "acme/widgets"

    def __init__(self, comments: list[Obj]) -> None:
        self.comments = comments

    def api(self, path: str) -> JSON:
        assert path.startswith("search/issues?")
        return {"items": []}

    def repo_api(self, path: str) -> JSON:
        if path.startswith("issues?labels="):
            issue: Obj = {"number": PARENT}
            return [issue]
        assert path.startswith(f"issues/{PARENT}/comments?")
        return [*self.comments]


class Inventory:
    def __init__(self, db: sqlite3.Connection) -> None:
        self.db = db
        self.reads = 0

    def read(self, sql: str, params: dict[str, object]) -> list[dict[str, object]]:
        self.reads += 1
        return [dict(row) for row in self.db.execute(sql, params)]

    def insert(self, repo: str, origin: str) -> None:
        self.db.execute(
            "INSERT INTO factory_state_events VALUES (?, ?, ?, ?, ?)",
            (repo, "factory_split", origin, '{"kind":"plan"}', f"split:plan:{PARENT}"),
        )


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Iterator[Inventory]:
    db = sqlite3.connect(":memory:")
    try:
        db.row_factory = sqlite3.Row
        db.execute("CREATE TABLE factory_state_events (repo, event_type, origin, detail, event_id)")
        inventory = Inventory(db)
        libsql = runtime.module("factory_libsql")
        monkeypatch.setenv(libsql.URL_ENV, "https://example.invalid")
        monkeypatch.setattr(libsql, "connect", lambda: inventory)
        yield inventory
    finally:
        db.close()


def test_split_reports_missing_then_stored_from_exact_trusted_plan(store: Inventory) -> None:
    hub = Hub(history())
    store.insert("other/repo", "github-actions")
    store.insert(hub.repo, "untrusted")
    [missing] = splits.recent(cast(GitHub, hub), since=SINCE)
    assert missing.state == "plan accepted; no trusted plan is stored"
    assert store.reads == 1
    store.insert(hub.repo, "github-actions")
    [stored] = splits.recent(cast(GitHub, hub), since=SINCE)
    assert stored.state == "plan accepted; trusted plan is stored"
    assert store.reads == 2


def test_stored_plan_wins_over_lost_acknowledgment_without_recounting_attempt(
    store: Inventory,
) -> None:
    hub = Hub(history(failed_write=True))
    [missing] = splits.recent(cast(GitHub, hub), since=SINCE)
    assert missing.state == "plan accepted; no trusted plan is stored; retry start unconfirmed"
    assert missing.used_runs == 0
    store.insert(hub.repo, "github-actions")
    [stored] = splits.recent(cast(GitHub, hub), since=SINCE)
    assert stored.state == "plan accepted; trusted plan is stored"
    assert stored.used_runs == 0


def test_capped_history_never_proves_a_missing_plan(store: Inventory) -> None:
    [result] = splits.recent(cast(GitHub, Hub(history() * 100)), since=SINCE)
    assert result.state == "plan accepted; storage not confirmed by this view"
    assert store.reads == 0


def test_unavailable_store_never_proves_a_missing_plan() -> None:
    [result] = splits.recent(cast(GitHub, Hub(history())), since=SINCE)
    assert result.state == "plan accepted; storage not confirmed by this view"


def test_store_read_failure_never_proves_a_missing_plan(
    store: Inventory, monkeypatch: pytest.MonkeyPatch
) -> None:
    def offline(_sql: str, _params: dict[str, object]) -> list[dict[str, object]]:
        raise OSError("offline")

    monkeypatch.setattr(store, "read", offline)
    [result] = splits.recent(cast(GitHub, Hub(history())), since=SINCE)
    assert result.state == "plan accepted; storage not confirmed by this view"
