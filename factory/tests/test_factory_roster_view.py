"""The roster shares raw latest-per-worker rows, never the projected view.

The seven-day window is rechecked per call: a snapshot whose rows cross the
boundary is abandoned for a live fetch, so projection inputs stay exact for
identical inputs. Unset, expired or malformed caches read live.
"""

from __future__ import annotations

import importlib
import json
import time
from datetime import UTC, datetime
from pathlib import Path

import factory_roster_view as roster_view
import pytest

from tests import turso_support as support

events = importlib.import_module("factory_turso_events")

REPO = "acme/widgets"
NOW = 1_700_000_000
SQL = "SELECT event_type, detail, created_at FROM factory_state_events"


class ViewDb:
    def __init__(self):
        self.calls = 0
        self.rows = []

    def read(self, sql, params):
        assert sql == SQL
        assert params["repo"] and params["origin"] == "github-actions"
        self.calls += 1
        return self.rows


def seeded() -> ViewDb:
    db = ViewDb()
    db.rows = [
        {"event_type": "worker_completed", "detail": "{}", "created_at": NOW - 604800 + 10},
        {"event_type": "worker_heartbeat", "detail": "{}", "created_at": NOW - 60},
    ]
    return db


def test_latest_rows_fetched_once_per_roster_pass(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_ROSTER_VIEW_CACHE", str(tmp_path / "view.json"))
    db = seeded()
    for _ in range(12):
        assert roster_view.latest_rows(db, REPO, SQL, "github-actions", NOW) == db.rows
    assert db.calls == 1


def test_window_boundary_crossing_refetches(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_ROSTER_VIEW_CACHE", str(tmp_path / "view.json"))
    db = seeded()
    roster_view.latest_rows(db, REPO, SQL, "github-actions", NOW)
    # Five seconds later every cached row is still inside the window: reuse.
    roster_view.latest_rows(db, REPO, SQL, "github-actions", NOW + 5)
    assert db.calls == 1
    # Eleven seconds later the oldest row has crossed the seven-day boundary:
    # the snapshot is abandoned and refetched live, exactly like a live read.
    roster_view.latest_rows(db, REPO, SQL, "github-actions", NOW + 11)
    assert db.calls == 2
    # Wrong repo and TTL expiry also read live.
    roster_view.latest_rows(db, "acme/another", SQL, "github-actions", NOW + 11)
    roster_view.latest_rows(db, REPO, SQL, "github-actions", NOW + 200)
    assert db.calls == 4


def test_unset_env_reads_live_every_time(monkeypatch):
    monkeypatch.delenv("FACTORY_ROSTER_VIEW_CACHE", raising=False)
    db = seeded()
    for _ in range(3):
        roster_view.latest_rows(db, REPO, SQL, "github-actions", NOW)
    assert db.calls == 3


def test_malformed_cache_reads_live_and_republishes(tmp_path, monkeypatch):
    path = tmp_path / "view.json"
    path.write_text(
        json.dumps(
            {
                "at": NOW,
                "repo": REPO,
                "payload": [{"event_type": "worker_completed", "detail": "{}", "created_at": "x"}],
            }
        )
    )
    monkeypatch.setenv("FACTORY_ROSTER_VIEW_CACHE", str(path))
    db = seeded()
    assert roster_view.latest_rows(db, REPO, SQL, "github-actions", NOW) == db.rows
    assert roster_view.latest_rows(db, REPO, SQL, "github-actions", NOW + 1) == db.rows
    assert db.calls == 1


def test_failed_fetch_not_published(tmp_path, monkeypatch):
    path = tmp_path / "view.json"
    monkeypatch.setenv("FACTORY_ROSTER_VIEW_CACHE", str(path))
    db = seeded()

    def failing(*args):
        raise RuntimeError("connection lost")

    monkeypatch.setattr(db, "read", failing)
    with pytest.raises(RuntimeError, match="connection lost"):
        roster_view.latest_rows(db, REPO, SQL, "github-actions", NOW)
    assert not path.exists()


@pytest.fixture(params=support.kinds())
def env(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    with support.bound(request.param, tmp_path / "state.sqlite", monkeypatch) as (db, repo):
        yield db, repo


def _seed(db, repo: str) -> None:
    stamp = int(time.time())
    rows = [
        {
            "event_type": "worker_started",
            "event_id": f"{repo}:1",
            "age": 900,
            "worker": "11",
            "run_id": "501",
            "status": "running",
            "observed_at": datetime.fromtimestamp(stamp - 900, UTC).isoformat(),
        },
        {
            "event_type": "worker_completed",
            "event_id": f"{repo}:2",
            "age": 800,
            "worker": "11",
            "run_id": "501",
            "outcome_class": "success",
            "observed_at": datetime.fromtimestamp(stamp - 800, UTC).isoformat(),
        },
        {
            "event_type": "worker_heartbeat",
            "event_id": f"{repo}:3",
            "age": 100,
            "worker": "11",
            "run_id": "501",
            "status": "running",
            "observed_at": datetime.fromtimestamp(stamp - 100, UTC).isoformat(),
        },
    ]
    events.record_events(repo, rows)
    db.batch(
        [
            (
                "UPDATE factory_state_events SET created_at = unixepoch() - :age"
                " WHERE repo = :repo AND event_id = :id",
                {"age": row["age"], "repo": repo, "id": row["event_id"]},
            )
            for row in rows
        ]
    )


def test_export_view_fetches_latest_rows_once_per_pass(env, monkeypatch, tmp_path) -> None:
    db, repo = env
    _seed(db, repo)
    observed = []
    original_reads = type(db).reads

    def record_reads(store, statements, *args, **kwargs):
        observed.extend(sql for sql, _params in statements)
        return original_reads(store, statements, *args, **kwargs)

    monkeypatch.setattr(type(db), "reads", record_reads)
    monkeypatch.setenv("FACTORY_ROSTER_VIEW_CACHE", str(tmp_path / "view.json"))
    first = events.export_view(repo)
    second = events.export_view(repo)
    assert first == second
    assert first["attempts"]["11"]["attempt outcome"] == "success"
    assert first["heartbeats"]["11"]["outcome"] == "running"
    assert sum("RECURSIVE" in q for q in observed) == 1
