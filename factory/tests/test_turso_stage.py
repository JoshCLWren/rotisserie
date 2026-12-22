"""Item stage records on a SQLite store file: claim fencing, backfill, upgrade (#742)."""

from __future__ import annotations

import importlib
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests import turso_support as support

core = importlib.import_module("factory_turso_core")
libsql = importlib.import_module("factory_libsql")
stage = importlib.import_module("factory_turso_stage")
leases = importlib.import_module("factory_turso_leases")


@pytest.fixture
def bound(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Any, str]]:
    with support.bound("file", tmp_path / "store.db", monkeypatch) as pair:
        yield pair


def records(repo: str) -> dict[int, tuple[str | None, str]]:
    return stage.read_projection_facts(repo)[1]


def test_a_stage_is_recorded_only_while_the_claim_holds_the_item(bound: Any) -> None:
    _db, repo = bound
    assert stage.record_stage(repo, 7, "factory:review", "not-a-claim") is False
    token = leases.acquire_operation_lease(repo, "test", 7)
    assert stage.record_stage(repo, 8, "factory:review", token) is False
    assert stage.record_stage(repo, 7, "factory:review", token) is True
    assert stage.record_stage(repo, 7, None, token) is True
    assert records(repo) == {7: (None, "recorded")}
    leases.release_operation_lease(repo, 7, token, "done")
    assert stage.record_stage(repo, 7, "factory:ci", token) is False
    assert records(repo) == {7: (None, "recorded")}


def test_backfill_marks_inferred_and_never_replaces_a_recorded_stage(bound: Any) -> None:
    _db, repo = bound
    token = leases.acquire_operation_lease(repo, "test", 1)
    stage.record_stage(repo, 1, "factory:ci", token)
    assert stage.backfill_inferred(repo, {1: "factory:review", 2: "factory:review"}) == [2]
    assert stage.backfill_inferred(repo, {2: "factory:review"}) == []
    assert stage.backfill_inferred(repo, {2: "factory:ready"}) == [2]
    assert records(repo) == {1: ("factory:ci", "recorded"), 2: ("factory:ready", "inferred")}


def test_a_ready_item_moves_to_repair_without_a_claim(bound: Any) -> None:
    _db, repo = bound
    token = leases.acquire_operation_lease(repo, "test", 1)
    stage.record_stage(repo, 1, "factory:ready", token)
    leases.release_operation_lease(repo, 1, token, "done")
    assert stage.demote_ready(repo, {1: "factory:ci", 2: "factory:changes-requested"}) == [1, 2]
    assert records(repo) == {
        1: ("factory:ci", "recorded"),
        2: ("factory:changes-requested", "recorded"),
    }
    token = leases.acquire_operation_lease(repo, "test", 3)
    stage.record_stage(repo, 3, "factory:building", token)
    leases.release_operation_lease(repo, 3, token, "done")
    assert stage.demote_ready(repo, {3: "factory:ci"}) == []
    assert records(repo)[3] == ("factory:building", "recorded")


def test_an_unknown_stage_is_refused(bound: Any) -> None:
    _db, repo = bound
    with pytest.raises(ValueError, match="invalid stage record"):
        stage.backfill_inferred(repo, {1: "factory:blocked"})


def test_an_unconfigured_store_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FACTORY_STATE_SQLITE", raising=False)
    monkeypatch.delenv("FACTORY_TURSO_URL", raising=False)
    core.use_store(None)
    with pytest.raises(libsql.StoreUnavailable):
        stage.read_projection_facts("owner/repo")


def test_a_version_10_store_gains_the_stage_table(tmp_path: Path) -> None:
    path = tmp_path / "store.db"
    store = libsql.FileStore(str(path))
    libsql.ensure_schema(store)
    with sqlite3.connect(path) as db:
        db.execute("DROP TABLE factory_item_stage")
        db.execute("DELETE FROM _schema_version WHERE version > 10")
    assert libsql.ensure_schema(store) is True
    assert "factory_item_stage" in libsql.present_objects(store)
