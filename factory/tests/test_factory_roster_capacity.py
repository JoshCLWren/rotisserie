"""The roster shares raw capacity-cooldown rows, never the converted state.

Expiry is rechecked per call and the account/pool conversion recomputes
from the shared rows. Unset, expired or malformed caches read live.
"""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime
from pathlib import Path

import factory_roster_capacity as roster_capacity
import factory_turso_backoff as backoff
import pytest

from tests import turso_support as support

REPO = "acme/widgets"
NOW = 1_700_000_000


class CapacityDb:
    def __init__(self):
        self.calls = 0
        self.rows = []

    def read(self, sql, params):
        assert "factory_backoff" in sql and "'provider', 'pool'" in sql
        assert params["repo"]
        self.calls += 1
        return self.rows


def backoff_row(kind: str, source: str, expires_at: int) -> dict:
    return {
        "backoff_key": f"{kind}:{REPO}:{source}",
        "repo": REPO,
        "kind": kind,
        "source": source,
        "model": None,
        "outcome": "provider_quota",
        "streak": 2,
        "next_retry_at": None,
        "expires_at": expires_at,
        "updated_at": NOW - 10,
        "detail": "{}",
    }


def seeded() -> CapacityDb:
    db = CapacityDb()
    db.rows = [
        backoff_row("provider", "groq", NOW + 30),
        backoff_row("pool", "nvidia", NOW + 600),
        backoff_row("provider", "stale", NOW - 1),
    ]
    return db


def test_capacity_rows_fetched_once_per_roster_pass(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_ROSTER_CAPACITY_CACHE", str(tmp_path / "capacity.json"))
    db = seeded()
    for _ in range(12):
        rows = roster_capacity.capacity_rows(db, REPO, NOW)
        assert [row["source"] for row in rows] == ["groq", "nvidia"]
    assert db.calls == 1


def test_expiry_recomputed_from_shared_rows(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_ROSTER_CAPACITY_CACHE", str(tmp_path / "capacity.json"))
    db = seeded()
    roster_capacity.capacity_rows(db, REPO, NOW)
    rows = roster_capacity.capacity_rows(db, REPO, NOW + 31)
    assert [row["source"] for row in rows] == ["nvidia"]
    assert db.calls == 1
    roster_capacity.capacity_rows(db, "acme/another", NOW + 31)
    roster_capacity.capacity_rows(db, REPO, NOW + 200)
    assert db.calls == 3


def test_conversion_unchanged_from_shared_rows(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_ROSTER_CAPACITY_CACHE", str(tmp_path / "capacity.json"))
    db = CapacityDb()
    far = int(time.time()) + 3600
    db.rows = [backoff_row("provider", "groq", far), backoff_row("pool", "nvidia", far)]
    for _ in range(3):
        found = backoff.active_capacity_cooldowns(db, REPO)
        assert set(found["account"]) == {"groq"}
        assert set(found["pool"]) == {"nvidia"}
        assert found["account"]["groq"]["outcome"] == "provider_quota"
        assert found["account"]["groq"]["until"] == datetime.fromtimestamp(far, UTC)
    assert db.calls == 1


def test_unset_env_reads_live_every_time(monkeypatch):
    monkeypatch.delenv("FACTORY_ROSTER_CAPACITY_CACHE", raising=False)
    db = seeded()
    for _ in range(3):
        roster_capacity.capacity_rows(db, REPO, NOW)
    assert db.calls == 3


def test_malformed_cache_reads_live_and_republishes(tmp_path, monkeypatch):
    path = tmp_path / "capacity.json"
    path.write_text(
        json.dumps(
            {"at": NOW, "repo": REPO, "payload": [{"kind": "provider", "source": "groq"}]}
        )
    )
    monkeypatch.setenv("FACTORY_ROSTER_CAPACITY_CACHE", str(path))
    db = seeded()
    rows = roster_capacity.capacity_rows(db, REPO, NOW)
    assert [row["source"] for row in rows] == ["groq", "nvidia"]
    roster_capacity.capacity_rows(db, REPO, NOW + 1)
    assert db.calls == 1


def test_failed_fetch_not_published(tmp_path, monkeypatch):
    path = tmp_path / "capacity.json"
    monkeypatch.setenv("FACTORY_ROSTER_CAPACITY_CACHE", str(path))
    db = seeded()

    def failing(*args):
        raise RuntimeError("connection lost")

    monkeypatch.setattr(db, "read", failing)
    with pytest.raises(RuntimeError, match="connection lost"):
        roster_capacity.capacity_rows(db, REPO, NOW)
    assert not path.exists()


@pytest.fixture(params=support.kinds())
def env(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    with support.bound(request.param, tmp_path / "state.sqlite", monkeypatch) as (db, repo):
        yield db, repo


def test_active_capacity_cooldowns_fetched_once_per_pass(env, monkeypatch, tmp_path) -> None:
    db, repo = env
    db.batch(
        [
            (
                "INSERT INTO factory_backoff (backoff_key, repo, kind, source, outcome,"
                " expires_at, updated_at) VALUES (:key, :repo, 'provider', 'groq',"
                " 'provider_quota', unixepoch() + 3600, unixepoch())",
                {"key": f"factory-provider-backoff-v1:{repo}:source:groq", "repo": repo},
            ),
            (
                "INSERT INTO factory_backoff (backoff_key, repo, kind, source, outcome,"
                " expires_at, updated_at) VALUES (:key, :repo, 'pool', 'nvidia',"
                " 'provider_quota', unixepoch() + 7200, unixepoch())",
                {"key": f"factory-pool-backoff-v1:{repo}:source:nvidia", "repo": repo},
            ),
        ]
    )
    observed = []
    original_reads = type(db).reads

    def record_reads(store, statements, *args, **kwargs):
        observed.extend(sql for sql, _params in statements)
        return original_reads(store, statements, *args, **kwargs)

    monkeypatch.setattr(type(db), "reads", record_reads)
    monkeypatch.setenv("FACTORY_ROSTER_CAPACITY_CACHE", str(tmp_path / "capacity.json"))
    first = backoff.active_capacity_cooldowns(db, repo)
    second = backoff.active_capacity_cooldowns(db, repo)
    assert first == second
    assert set(first["account"]) == {"groq"}
    assert set(first["pool"]) == {"nvidia"}
    assert sum("'provider', 'pool'" in q for q in observed) == 1
