"""The roster shares raw exclusion rows, never the exclusion decision.

Blocking-health and model-backoff deadlines are recomputed from the shared
rows on every call; unknown, retired and expired rows keep the SQL rule's
meaning. Unset, expired, malformed or wrong-repo caches read live.
"""

from __future__ import annotations

import json
from pathlib import Path

import factory_roster_exclusions as roster_exclusions
import factory_turso_exports as exports
import pytest

from tests import turso_support as support

REPO = "acme/widgets"
NOW = 1_700_000_000


class ExclusionsDb:
    def __init__(self):
        self.calls = 0
        self.health = []
        self.backoffs = []

    def reads(self, statements):
        assert "factory_model_health" in statements[0][0]
        assert "factory_backoff" in statements[1][0]
        self.calls += 1
        return [self.health, self.backoffs]


def health_row(model: str, status: str, until: int | None, end: int | None) -> dict:
    return {
        "source": "groq",
        "model": model,
        "status": status,
        "last_outcome": "provider_quota",
        "cooldown_until": until,
        "cooldown_end": end,
    }


def backoff_row(model: str, expires_at: int) -> dict:
    return {
        "kind": "model",
        "source": "groq",
        "model": model,
        "outcome": "provider_quota",
        "expires_at": expires_at,
        "updated_at": NOW,
        "detail": "{}",
    }


def seeded() -> ExclusionsDb:
    db = ExclusionsDb()
    db.health = [
        health_row("kimi", "cooling", NOW + 30, NOW + 30),
        health_row("old", "retired", None, None),
        health_row("stale", "cooling", NOW - 5, NOW - 5),
    ]
    db.backoffs = [backoff_row("k2", NOW + 600), backoff_row("k3", NOW - 1)]
    return db


def test_exclusion_rows_fetched_once_per_roster_pass(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_ROSTER_EXCLUSIONS_CACHE", str(tmp_path / "exclusions.json"))
    db = seeded()
    for _ in range(12):
        health, backoffs = roster_exclusions.exclusion_rows(db, REPO, NOW)
        assert [row["model"] for row in health] == ["kimi", "old"]
        assert [row["model"] for row in backoffs] == ["k2"]
    assert db.calls == 1


def test_deadlines_recomputed_from_shared_rows(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_ROSTER_EXCLUSIONS_CACHE", str(tmp_path / "exclusions.json"))
    db = seeded()
    health, _ = roster_exclusions.exclusion_rows(db, REPO, NOW)
    assert [row["model"] for row in health] == ["kimi", "old"]
    # Still inside the 60s cache bound: the cooling deadline has passed, the
    # retired row never expires, and no new fetch happens.
    health, _ = roster_exclusions.exclusion_rows(db, REPO, NOW + 31)
    assert [row["model"] for row in health] == ["old"]
    assert db.calls == 1


def test_unset_expired_and_wrong_repo_read_live(tmp_path, monkeypatch):
    db = seeded()
    monkeypatch.delenv("FACTORY_ROSTER_EXCLUSIONS_CACHE", raising=False)
    roster_exclusions.exclusion_rows(db, REPO, NOW)
    roster_exclusions.exclusion_rows(db, REPO, NOW)
    assert db.calls == 2
    monkeypatch.setenv("FACTORY_ROSTER_EXCLUSIONS_CACHE", str(tmp_path / "exclusions.json"))
    roster_exclusions.exclusion_rows(db, REPO, NOW)
    roster_exclusions.exclusion_rows(db, "acme/another", NOW)
    roster_exclusions.exclusion_rows(db, REPO, NOW + 61)
    assert db.calls == 5


def test_malformed_cache_reads_live_and_republishes(tmp_path, monkeypatch):
    path = tmp_path / "exclusions.json"
    path.write_text(
        json.dumps(
            {
                "at": NOW,
                "repo": REPO,
                "payload": {"health": [{"source": "groq", "model": "kimi"}], "backoffs": []},
            }
        )
    )
    monkeypatch.setenv("FACTORY_ROSTER_EXCLUSIONS_CACHE", str(path))
    db = seeded()
    health, _backoffs = roster_exclusions.exclusion_rows(db, REPO, NOW)
    assert [row["model"] for row in health] == ["kimi", "old"]
    roster_exclusions.exclusion_rows(db, REPO, NOW + 1)
    assert db.calls == 1


def test_failed_fetch_not_published(tmp_path, monkeypatch):
    path = tmp_path / "exclusions.json"
    monkeypatch.setenv("FACTORY_ROSTER_EXCLUSIONS_CACHE", str(path))
    db = seeded()

    def failing(*args):
        raise RuntimeError("connection lost")

    monkeypatch.setattr(db, "reads", failing)
    with pytest.raises(RuntimeError, match="connection lost"):
        roster_exclusions.exclusion_rows(db, REPO, NOW)
    assert not path.exists()


@pytest.fixture(params=support.kinds())
def env(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    with support.bound(request.param, tmp_path / "state.sqlite", monkeypatch) as (db, repo):
        yield db, repo


def test_export_model_exclusions_fetched_once_per_roster_pass(env, monkeypatch, tmp_path) -> None:
    db, repo = env
    support.health(db, repo, "groq", "kimi", "cooling", 3600, outcome="provider_quota")
    support.health(db, repo, "groq", "old", "retired", None, outcome="provider_quota")
    support.health(db, repo, "groq", "fine", "healthy", None, outcome="success")
    observed = []
    original_reads = type(db).reads

    def record_reads(store, statements, *args, **kwargs):
        observed.extend(sql for sql, _params in statements)
        return original_reads(store, statements, *args, **kwargs)

    monkeypatch.setattr(type(db), "reads", record_reads)
    monkeypatch.setenv("FACTORY_ROSTER_EXCLUSIONS_CACHE", str(tmp_path / "exclusions.json"))
    first = exports.export_model_exclusions(repo)
    second = exports.export_model_exclusions(repo)
    assert first == second
    assert {"kimi", "old"} <= set(first["groq"])
    assert "fine" not in first["groq"]
    assert sum("idx_factory_model_health_blocking" in q for q in observed) == 1
