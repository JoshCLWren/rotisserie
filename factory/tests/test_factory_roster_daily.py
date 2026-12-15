"""The roster shares today's assignment counts, never the budget decision.

Counts are re-projected onto each caller's sources, and a snapshot from a
previous UTC day is abandoned even inside the TTL. The claim batch's live
guard SQL is untouched and remains the exact check.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import factory_roster_daily as roster_daily
import factory_turso_operations as operations
import pytest

from tests import turso_support as support

REPO = "acme/widgets"
NOW = datetime(2026, 1, 1, 23, 59, 30, tzinfo=UTC).timestamp()


class DailyDb:
    def __init__(self):
        self.calls = 0
        self.rows = []

    def read(self, sql, params):
        assert "worker_assigned" in sql and "GROUP BY source" in sql
        assert params["repo"]
        self.calls += 1
        return self.rows


def seeded() -> DailyDb:
    db = DailyDb()
    db.rows = [{"source": "groq", "n": 3}, {"source": "nvidia", "n": 1}]
    return db


def test_daily_counts_fetched_once_per_roster_pass(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_ROSTER_DAILY_CACHE", str(tmp_path / "daily.json"))
    db = seeded()
    for _ in range(12):
        assert roster_daily.daily_counts(db, REPO, NOW) == {"groq": 3, "nvidia": 1}
    assert db.calls == 1


def test_utc_day_rollover_refetches_within_ttl(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_ROSTER_DAILY_CACHE", str(tmp_path / "daily.json"))
    db = seeded()
    roster_daily.daily_counts(db, REPO, NOW)
    # 20 seconds later is still the same UTC day: reuse.
    roster_daily.daily_counts(db, REPO, NOW + 20)
    assert db.calls == 1
    # 31 seconds later is the next UTC day: fresh in TTL terms, stale by day.
    roster_daily.daily_counts(db, REPO, NOW + 31)
    roster_daily.daily_counts(db, REPO, NOW + 36)
    assert db.calls == 2
    # Wrong repo also reads live.
    roster_daily.daily_counts(db, "acme/another", NOW + 36)
    assert db.calls == 3


def test_unset_env_reads_live_every_time(monkeypatch):
    monkeypatch.delenv("FACTORY_ROSTER_DAILY_CACHE", raising=False)
    db = seeded()
    for _ in range(3):
        roster_daily.daily_counts(db, REPO, NOW)
    assert db.calls == 3


def test_malformed_cache_reads_live_and_republishes(tmp_path, monkeypatch):
    path = tmp_path / "daily.json"
    path.write_text(
        json.dumps(
            {
                "at": NOW,
                "repo": REPO,
                "payload": {"day": "2026-01-01", "counts": {"groq": "three"}},
            }
        )
    )
    monkeypatch.setenv("FACTORY_ROSTER_DAILY_CACHE", str(path))
    db = seeded()
    assert roster_daily.daily_counts(db, REPO, NOW) == {"groq": 3, "nvidia": 1}
    assert roster_daily.daily_counts(db, REPO, NOW + 1) == {"groq": 3, "nvidia": 1}
    assert db.calls == 1


def test_failed_fetch_not_published(tmp_path, monkeypatch):
    path = tmp_path / "daily.json"
    monkeypatch.setenv("FACTORY_ROSTER_DAILY_CACHE", str(path))
    db = seeded()

    def failing(*args):
        raise RuntimeError("connection lost")

    monkeypatch.setattr(db, "read", failing)
    with pytest.raises(RuntimeError, match="connection lost"):
        roster_daily.daily_counts(db, REPO, NOW)
    assert not path.exists()


@pytest.fixture(params=support.kinds())
def env(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    with support.bound(request.param, tmp_path / "state.sqlite", monkeypatch) as (db, repo):
        yield db, repo


def test_daily_usage_fetched_once_per_roster_pass(env, monkeypatch, tmp_path) -> None:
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
    # Merged wiring: operations.daily_usage now rides #601's shared
    # assignment-rows fetch (per-caller UTC-day cutoff), not this module's
    # precomputed-counts cache. The fetch-once guarantee is asserted on the
    # assignment-rows read exactly as before.
    observed: list[str] = []
    original_read = type(db).read

    def record_read(store, sql, *args, **kwargs):
        if "worker_assigned" in sql:
            observed.append(sql)
        return original_read(store, sql, *args, **kwargs)

    monkeypatch.setattr(type(db), "read", record_read)
    monkeypatch.setenv("FACTORY_ROSTER_DAILY_USAGE_CACHE", str(tmp_path / "daily-usage.json"))
    expected = {"nvidia": 2, "opencode-free": 1, "mistral": 0}
    for _ in range(12):
        assert operations.daily_usage(repo, ["nvidia", "opencode-free", "mistral"]) == expected
    assert len(observed) == 1
