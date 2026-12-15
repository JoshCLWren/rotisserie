"""The roster shares raw assignment rows, never the daily counts.

Per-source counts and the UTC day cutoff are recomputed from the shared
rows on every call against the caller's clock. Unset, expired, malformed
or wrong-repo caches read live; a failed fetch propagates and publishes
nothing.
"""

from __future__ import annotations

import importlib
from datetime import UTC, datetime
from pathlib import Path

import factory_roster_daily_usage as daily
import pytest

from tests import turso_support as support

operations = importlib.import_module("factory_turso_operations")

REPO = "acme/widgets"
DAY_START = int(datetime(2026, 11, 23, tzinfo=UTC).timestamp())
NOW = DAY_START + 13 * 3600 + 40 * 60


class FakeDb:
    def __init__(self):
        self.calls = 0
        self.rows: list[dict] = []
        self.failure: Exception | None = None

    def read(self, sql, params):
        assert "worker_assigned" in sql
        assert params["repo"]
        self.calls += 1
        if self.failure is not None:
            raise self.failure
        return self.rows


def seeded() -> FakeDb:
    db = FakeDb()
    db.rows = [
        {"source": "alpha", "created_at": DAY_START - 3600},
        {"source": "alpha", "created_at": DAY_START + 60},
        {"source": "beta", "created_at": DAY_START + 120},
        {"source": None, "created_at": DAY_START + 60},
    ]
    return db


def test_assignment_rows_fetched_once_per_roster_pass(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_ROSTER_DAILY_USAGE_CACHE", str(tmp_path / "daily.json"))
    db = seeded()
    for _ in range(12):
        assert daily.assignment_rows(db, REPO, NOW) == db.rows
    assert db.calls == 1
    # A different repo and an expired entry each read live again.
    daily.assignment_rows(db, "acme/another", NOW)
    daily.assignment_rows(db, REPO, NOW + 61)
    assert db.calls == 3


def test_daily_counts_recompute_the_day_cutoff_per_caller():
    rows = seeded().rows
    assert daily.daily_counts(rows, ["alpha", "beta", "none"], NOW) == {
        "alpha": 1,
        "beta": 1,
        "none": 0,
    }
    # Before midnight the same rows belong to yesterday: the pre-midnight
    # assignment counts, and a requested source with no rows stays zero.
    assert daily.daily_counts(rows, ["alpha", "beta"], DAY_START - 1800) == {
        "alpha": 2,
        "beta": 1,
    }
    # Exactly at midnight only rows at or after the cutoff count.
    assert daily.daily_counts(rows, ["alpha"], DAY_START) == {"alpha": 1}
    assert daily.daily_counts([], ["alpha"], NOW) == {"alpha": 0}


def test_cached_rows_serve_both_sides_of_midnight(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_ROSTER_DAILY_USAGE_CACHE", str(tmp_path / "daily.json"))
    db = seeded()
    # Distinct sources per side of midnight: alpha assigned twice yesterday,
    # beta exactly at midnight (the >= cutoff counts it for a caller whose
    # day starts there, matching the SQL predicate).
    db.rows = [
        {"source": "alpha", "created_at": DAY_START - 3600},
        {"source": "alpha", "created_at": DAY_START - 60},
        {"source": "beta", "created_at": DAY_START},
    ]
    before = daily.assignment_rows(db, REPO, DAY_START - 30)
    after = daily.assignment_rows(db, REPO, DAY_START + 15)
    assert db.calls == 1
    assert daily.daily_counts(before, ["alpha"], DAY_START - 30) == {"alpha": 2}
    assert daily.daily_counts(after, ["alpha", "beta"], DAY_START + 15) == {
        "alpha": 0,
        "beta": 1,
    }


def test_unset_env_reads_live_every_time(monkeypatch):
    monkeypatch.delenv("FACTORY_ROSTER_DAILY_USAGE_CACHE", raising=False)
    db = seeded()
    for _ in range(3):
        daily.assignment_rows(db, REPO, NOW)
    assert db.calls == 3


def test_malformed_cache_reads_live_and_republishes(tmp_path, monkeypatch):
    cache = tmp_path / "daily.json"
    cache.write_text("not json")
    monkeypatch.setenv("FACTORY_ROSTER_DAILY_USAGE_CACHE", str(cache))
    db = seeded()
    assert daily.assignment_rows(db, REPO, NOW) == db.rows
    assert daily.assignment_rows(db, REPO, NOW) == db.rows
    assert db.calls == 1
    cache.write_text('{"at": 1, "repo": "acme/widgets", "payload": [{"source": 1}]}')
    assert daily.assignment_rows(db, REPO, NOW) == db.rows
    assert db.calls == 2


def test_failed_fetch_propagates_and_publishes_nothing(tmp_path, monkeypatch):
    cache = tmp_path / "daily.json"
    monkeypatch.setenv("FACTORY_ROSTER_DAILY_USAGE_CACHE", str(cache))
    db = seeded()
    db.failure = RuntimeError("store unavailable")
    with pytest.raises(RuntimeError, match="store unavailable"):
        daily.assignment_rows(db, REPO, NOW)
    assert not cache.exists()


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    with support.bound("file", tmp_path / "state.sqlite", monkeypatch) as (db, repo):
        yield db, repo


def test_daily_usage_shares_one_fetch_across_calls(env, tmp_path, monkeypatch) -> None:
    db, repo = env
    statements = [
        support.core.event_insert(
            repo,
            "github-actions",
            "worker_assigned",
            {"event_id": f"{repo}:assigned:{n}", "worker": worker, "source": source},
            subject_type="worker",
            subject_number=int(worker),
        )
        for n, (worker, source) in enumerate(
            (("41", "nvidia"), ("42", "opencode-free"), ("41", "nvidia"))
        )
    ]
    db.batch(statements)
    monkeypatch.setenv(
        "FACTORY_ROSTER_DAILY_USAGE_CACHE", str(tmp_path / "daily.json")
    )
    calls = []
    original = db.read

    def capture(sql, params=None):
        calls.append(sql)
        return original(sql, params)

    monkeypatch.setattr(db, "read", capture)
    try:
        expected = {"nvidia": 2, "opencode-free": 1, "mistral": 0}
        assert operations.daily_usage(repo, ["nvidia", "opencode-free", "mistral"]) == expected
        assert operations.daily_usage(repo, ["nvidia", "opencode-free", "mistral"]) == expected
        fetches = [sql for sql in calls if "worker_assigned" in sql]
        assert len(fetches) == 1
    finally:
        support.cleanup(db, repo)
