"""The roster shares raw stage-retry and loop-evidence rows, never the decision.

Each worker still recomputes current commit/stage matches, cooldown deadlines,
park heads, windows and exemptions from the shared rows. Unset, expired,
malformed or wrong-tag caches read the store live.
"""

from __future__ import annotations

import json

import factory_turso_loops as loops
import factory_turso_operations as ops
import pytest

REPO = "acme/widgets"
HEAD = "a" * 40
OTHER = "b" * 40
NOW = 1_700_000_000


class StageDb:
    def __init__(self):
        self.reads = 0
        self.rows = []

    def read(self, sql, params):
        assert "factory_pr_stage_retry" in sql
        assert params["repo"]
        self.reads += 1
        return self.rows


class LoopDb:
    def __init__(self):
        self.calls = 0
        self.runs = []
        self.parks = []

    def reads(self, statements):
        assert any("worker_completed" in sql for sql, _ in statements)
        assert any("idx_factory_events_loop_parks" in sql for sql, _ in statements)
        self.calls += 1
        return [self.runs, self.parks]


def stage_row(pr: int, head: str, retry_after: int, stage: str = "factory:review") -> dict:
    return {"pr_number": pr, "head_sha": head, "stage": stage, "retry_after": retry_after}


def test_stage_retry_rows_fetched_once_per_roster_pass(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_ROSTER_STAGE_RETRY_CACHE", str(tmp_path / "stage.json"))
    db = StageDb()
    db.rows = [stage_row(7, HEAD, NOW + 300)]
    for _ in range(12):
        assert ops._stage_retry_rows(db, REPO, NOW) == db.rows
    assert db.reads == 1
    # A different repo and an expired entry each read live again.
    assert ops._stage_retry_rows(db, "acme/another", NOW) == db.rows
    assert ops._stage_retry_rows(db, REPO, NOW + 61) == db.rows
    assert db.reads == 3


def test_cooling_filter_recomputed_from_shared_rows():
    rows = [stage_row(7, HEAD, NOW + 300), stage_row(9, OTHER, NOW - 1)]
    heads = {7: (HEAD, "factory:review"), 9: (OTHER, "factory:review")}
    assert ops._cooling_from_rows(rows, heads, NOW) == {7}
    assert ops._cooling_from_rows(rows, {7: (OTHER, "factory:review")}, NOW) == set()
    assert ops._cooling_from_rows(rows, {7: (HEAD, "factory:ci")}, NOW) == set()
    # The deadline is rechecked per call, not frozen into the shared rows.
    assert ops._cooling_from_rows(rows, heads, NOW + 301) == set()


def test_loop_rows_fetched_once_and_tagged_by_window(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_ROSTER_LOOP_CACHE", str(tmp_path / "loop.json"))
    db = LoopDb()
    for _ in range(12):
        payload = loops._loop_rows(db, REPO, 86_400, NOW)
        assert payload == {"runs": [], "parks": []}
    assert db.calls == 1
    # A different evidence window is a different query shape: read live.
    loops._loop_rows(db, REPO, 3_600, NOW)
    assert db.calls == 2


def test_held_recomputes_park_from_shared_rows(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_ROSTER_LOOP_CACHE", str(tmp_path / "loop.json"))
    monkeypatch.delenv("FACTORY_LOOP_RUNS", raising=False)
    monkeypatch.delenv("FACTORY_LOOP_WINDOW_SECONDS", raising=False)
    db = LoopDb()
    db.parks = [
        {
            "id": 1,
            "created_at": NOW,
            "pr": "7",
            "head": HEAD,
            "stage": "factory:review",
            "kind": loops.loop.PARK_KIND,
        }
    ]
    for _ in range(12):
        assert loops.held(db, REPO, {7: HEAD}) == {7: loops.PARKED}
    assert db.calls == 1
    # Same cached rows, different question: head and exemption still decide.
    assert loops.held(db, REPO, {7: OTHER}) == {}
    assert loops.held(db, REPO, {7: HEAD}, exempt={7}) == {}
    assert db.calls == 1


def test_unset_env_reads_live_every_time(monkeypatch):
    monkeypatch.delenv("FACTORY_ROSTER_STAGE_RETRY_CACHE", raising=False)
    monkeypatch.delenv("FACTORY_ROSTER_LOOP_CACHE", raising=False)
    stage = StageDb()
    loop_db = LoopDb()
    for _ in range(3):
        ops._stage_retry_rows(stage, REPO, NOW)
        loops._loop_rows(loop_db, REPO, 86_400, NOW)
    assert stage.reads == 3
    assert loop_db.calls == 3


def test_malformed_cache_reads_live_and_republishes(tmp_path, monkeypatch):
    path = tmp_path / "stage.json"
    path.write_text(json.dumps({"at": NOW, "repo": REPO, "payload": [{"pr_number": 7}]}))
    monkeypatch.setenv("FACTORY_ROSTER_STAGE_RETRY_CACHE", str(path))
    db = StageDb()
    db.rows = [stage_row(7, HEAD, NOW + 300)]
    assert ops._stage_retry_rows(db, REPO, NOW) == db.rows
    assert ops._stage_retry_rows(db, REPO, NOW + 1) == db.rows
    assert db.reads == 1


def test_failed_fetch_not_published(tmp_path, monkeypatch):
    path = tmp_path / "stage.json"
    monkeypatch.setenv("FACTORY_ROSTER_STAGE_RETRY_CACHE", str(path))
    db = StageDb()

    def failing(*args):
        raise RuntimeError("connection lost")

    monkeypatch.setattr(db, "read", failing)
    with pytest.raises(RuntimeError, match="connection lost"):
        ops._stage_retry_rows(db, REPO, NOW)
    assert not path.exists()
