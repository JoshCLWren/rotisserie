"""The roster shares raw model-health rows, never the health decision.

Candidate-health projection and the stats cooling subset recompute their
deadline filters from the shared rows per call. Unset, expired, malformed
or wrong-repo caches read live.
"""

from __future__ import annotations

import json
from pathlib import Path

import factory_roster_health as roster_health
import factory_turso_exports as exports
import pytest

from tests import turso_support as support

REPO = "acme/widgets"
NOW = 1_700_000_000


class HealthDb:
    def __init__(self):
        self.calls = 0
        self.models = []
        self.providers = []

    def reads(self, statements):
        assert "factory_model_health" in statements[0][0]
        assert "factory_backoff" in statements[1][0]
        self.calls += 1
        return [self.models, self.providers]


def model_row(model: str, status: str, until: int | None, end: int | None) -> dict:
    return {
        "source": "groq",
        "model": model,
        "status": status,
        "last_outcome": "provider_quota",
        "cooldown_until": until,
        "cooldown_end": end,
        "updated_at": NOW - 10,
    }


def provider_row(source: str, expires_at: int) -> dict:
    return {"source": source, "outcome": "provider_quota", "expires_at": expires_at, "updated_at": NOW - 5}


def seeded() -> HealthDb:
    db = HealthDb()
    db.models = [
        model_row("kimi", "cooling", NOW + 30, NOW + 30),
        model_row("old", "retired", None, None),
        model_row("stale", "cooling", NOW - 5, NOW - 5),
        model_row("fine", "healthy", None, None),
    ]
    db.providers = [provider_row("groq", NOW + 30), provider_row("nvidia", NOW - 1)]
    return db


def test_health_rows_fetched_once_per_roster_pass(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_ROSTER_HEALTH_CACHE", str(tmp_path / "health.json"))
    db = seeded()
    for _ in range(12):
        models, providers = roster_health.health_rows(db, REPO, NOW)
        assert [row["model"] for row in models] == ["kimi", "old", "stale", "fine"]
        assert [row["source"] for row in providers] == ["groq"]
    assert db.calls == 1


def test_provider_expiry_recomputed_from_shared_rows(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_ROSTER_HEALTH_CACHE", str(tmp_path / "health.json"))
    db = seeded()
    _models, providers = roster_health.health_rows(db, REPO, NOW)
    assert [row["source"] for row in providers] == ["groq"]
    # Inside the TTL the provider deadline passes: filtered without a refetch.
    _models, providers = roster_health.health_rows(db, REPO, NOW + 31)
    assert providers == []
    assert db.calls == 1
    # Wrong repo and TTL expiry each read live again.
    roster_health.health_rows(db, "acme/another", NOW + 31)
    roster_health.health_rows(db, REPO, NOW + 61)
    assert db.calls == 3


def test_cooling_rows_subset_order_and_projection(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_ROSTER_HEALTH_CACHE", str(tmp_path / "health.json"))
    db = seeded()
    db.models.append(model_row("late", "unavailable", NOW + 9000, NOW + 9000))
    db.models.append(model_row("gone", "retired", NOW + 60, NOW + 60))
    db.models.append(model_row("nullcool", "cooling", None, None))
    cooling = roster_health.cooling_rows(db, REPO, NOW)
    # Old stats predicates for ALL statuses: cooldown_until > now AND
    # end > now. Retired NULL-end ("old", retirement writes until=NULL) and
    # non-retired NULL-end ("nullcool") are both excluded, exactly as the
    # SQL NULL comparisons behaved; a retired row with a future end ("gone")
    # is included. Then by end ascending.
    assert [(row["model"], row["cooldown_until"]) for row in cooling] == [
        ("kimi", NOW + 30),
        ("gone", NOW + 60),
        ("late", NOW + 9000),
    ]
    # At a later caller clock inside the TTL the deadlines are recomputed.
    cooling = roster_health.cooling_rows(db, REPO, NOW + 31)
    assert [row["model"] for row in cooling] == ["gone", "late"]
    assert db.calls == 1


def test_unset_env_reads_live_every_time(monkeypatch):
    monkeypatch.delenv("FACTORY_ROSTER_HEALTH_CACHE", raising=False)
    db = seeded()
    for _ in range(3):
        roster_health.health_rows(db, REPO, NOW)
    assert db.calls == 3


def test_malformed_cache_reads_live_and_republishes(tmp_path, monkeypatch):
    path = tmp_path / "health.json"
    path.write_text(
        json.dumps(
            {
                "at": NOW,
                "repo": REPO,
                "payload": {"models": [{"source": "groq", "model": "kimi"}], "providers": []},
            }
        )
    )
    monkeypatch.setenv("FACTORY_ROSTER_HEALTH_CACHE", str(path))
    db = seeded()
    models, _providers = roster_health.health_rows(db, REPO, NOW)
    assert [row["model"] for row in models] == ["kimi", "old", "stale", "fine"]
    roster_health.health_rows(db, REPO, NOW + 1)
    assert db.calls == 1


def test_failed_fetch_not_published(tmp_path, monkeypatch):
    path = tmp_path / "health.json"
    monkeypatch.setenv("FACTORY_ROSTER_HEALTH_CACHE", str(path))
    db = seeded()

    def failing(*args):
        raise RuntimeError("connection lost")

    monkeypatch.setattr(db, "reads", failing)
    with pytest.raises(RuntimeError, match="connection lost"):
        roster_health.health_rows(db, REPO, NOW)
    assert not path.exists()


@pytest.fixture(params=support.kinds())
def env(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    with support.bound(request.param, tmp_path / "state.sqlite", monkeypatch) as (db, repo):
        yield db, repo


def test_candidate_health_fetched_once_per_roster_pass(env, monkeypatch, tmp_path) -> None:
    db, repo = env
    support.health(db, repo, "groq", "kimi", "cooling", 3600, outcome="provider_quota")
    support.health(db, repo, "groq", "fine", "healthy", None, outcome="success")
    observed = []
    original_reads = type(db).reads

    def record_reads(store, statements, *args, **kwargs):
        observed.extend(sql for sql, _params in statements)
        return original_reads(store, statements, *args, **kwargs)

    monkeypatch.setattr(type(db), "reads", record_reads)
    monkeypatch.setenv("FACTORY_ROSTER_HEALTH_CACHE", str(tmp_path / "health.json"))
    first = exports.export_candidate_health(repo)
    second = exports.export_candidate_health(repo)
    assert first == second
    assert {row["model"] for row in first["models"]} == {"kimi", "fine"}
    kimi = next(row for row in first["models"] if row["model"] == "kimi")
    assert kimi["until"] is not None and kimi["until"] > NOW
    assert sum("cooldown_end" in q for q in observed) == 1
