"""The roster shares raw worker-metrics rows, never the ranking decision.

Per-worker sums and the stats top-100 are recomputed from the shared rows
on every call. Unset, expired, malformed or wrong-repo caches read live.
"""

from __future__ import annotations

import json
from pathlib import Path

import factory_roster_metrics as metrics
import factory_turso_operations as operations
import pytest

from tests import turso_support as support

REPO = "acme/widgets"
NOW = 1_700_000_000


class MetricsDb:
    def __init__(self):
        self.calls = 0
        self.rows = []

    def read(self, sql, params):
        assert "factory_worker_metrics" in sql
        assert params["repo"]
        self.calls += 1
        return self.rows


def row(worker: str, model: str, attempts: int, productive: int) -> dict:
    return {
        "worker": worker,
        "source": "nvidia",
        "model": model,
        "attempts": attempts,
        "productive": productive,
        "completed": productive,
        "failures": attempts - productive,
    }


def seeded() -> MetricsDb:
    db = MetricsDb()
    db.rows = [
        row("42", "nvidia/b", 10, 7),
        row("41", "nvidia/a", 6, 1),
        row("41", "nvidia/a2", 4, 0),
    ]
    return db


def test_metrics_rows_fetched_once_per_roster_pass(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_ROSTER_METRICS_CACHE", str(tmp_path / "metrics.json"))
    db = seeded()
    for _ in range(12):
        assert metrics.metrics_rows(db, REPO, NOW) == db.rows
    assert db.calls == 1
    # A different repo and an expired entry each read live again.
    metrics.metrics_rows(db, "acme/another", NOW)
    metrics.metrics_rows(db, REPO, NOW + 61)
    assert db.calls == 3


def test_rank_scores_recomputed_from_shared_rows():
    db = seeded()
    scores = metrics.rank_scores(db.rows, ["41", "42", "43"])
    # 41 sums across both of its model rows; 43 has no metrics and is absent,
    # so the caller applies its missing-worker default exactly as before.
    assert scores == {"41": (1, 10), "42": (7, 10)}
    assert metrics.rank_scores(db.rows, []) == {}


def test_stats_workers_recomputed_with_limit_and_stable_ties():
    rows = [row("b", "m", 5, 3), row("a", "m", 5, 3), row("c", "m", 9, 4)]
    rows += [row(f"w{i}", "m", 1, 0) for i in range(150)]
    top = metrics.stats_workers(rows)
    assert len(top) == 100
    assert [entry["worker"] for entry in top[:3]] == ["c", "b", "a"]


def test_unset_env_reads_live_every_time(monkeypatch):
    monkeypatch.delenv("FACTORY_ROSTER_METRICS_CACHE", raising=False)
    db = seeded()
    for _ in range(3):
        metrics.metrics_rows(db, REPO, NOW)
    assert db.calls == 3


def test_malformed_cache_reads_live_and_republishes(tmp_path, monkeypatch):
    path = tmp_path / "metrics.json"
    path.write_text(
        json.dumps({"at": NOW, "repo": REPO, "payload": [{"worker": "41", "attempts": 1}]})
    )
    monkeypatch.setenv("FACTORY_ROSTER_METRICS_CACHE", str(path))
    db = seeded()
    assert metrics.metrics_rows(db, REPO, NOW) == db.rows
    assert metrics.metrics_rows(db, REPO, NOW + 1) == db.rows
    assert db.calls == 1


def test_failed_fetch_not_published(tmp_path, monkeypatch):
    path = tmp_path / "metrics.json"
    monkeypatch.setenv("FACTORY_ROSTER_METRICS_CACHE", str(path))
    db = seeded()

    def failing(*args):
        raise RuntimeError("connection lost")

    monkeypatch.setattr(db, "read", failing)
    with pytest.raises(RuntimeError, match="connection lost"):
        metrics.metrics_rows(db, REPO, NOW)
    assert not path.exists()


@pytest.fixture(params=support.kinds())
def env(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    with support.bound(request.param, tmp_path / "state.sqlite", monkeypatch) as (db, repo):
        yield db, repo


def test_rank_and_stats_share_one_metrics_fetch(env, monkeypatch, tmp_path) -> None:
    db, repo = env
    db.batch(
        [
            (
                "INSERT INTO factory_worker_metrics (repo, worker, source, model, attempts,"
                " productive, updated_at) VALUES (:r, :w, 'nvidia', 'm', 10, :p, unixepoch())",
                {"r": repo, "w": worker, "p": productive},
            )
            for worker, productive in (("41", 1), ("42", 7))
        ]
    )
    support.use_roster(
        monkeypatch,
        {
            "41": ("nvidia", "nvidia/a"),
            "42": ("nvidia", "nvidia/b"),
            "43": ("opencode-free", "oc/big-pickle"),
        },
    )
    observed = []
    original_reads = type(db).reads

    def record_reads(store, statements, *args, **kwargs):
        observed.extend(sql for sql, _params in statements)
        return original_reads(store, statements, *args, **kwargs)

    monkeypatch.setattr(type(db), "reads", record_reads)
    monkeypatch.setenv("FACTORY_ROSTER_METRICS_CACHE", str(tmp_path / "metrics.json"))
    assert operations.rank_workers(repo, ["41", "43", "42"]) == ["42", "43", "41"]
    first = operations.stats(repo)
    assert operations.stats(repo) == first
    assert operations.rank_workers(repo, ["41", "43", "42"]) == ["42", "43", "41"]
    assert [entry["worker"] for entry in first["workers"]] == ["42", "41"]
    assert sum("factory_worker_metrics" in q for q in observed) == 1
