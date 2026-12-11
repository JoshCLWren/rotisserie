"""The roster shares historical review-abort rows, not eligibility or live holds."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import factory_turso_operations as ops
import pytest

REPO = "acme/widgets"
HEAD = "a" * 40
OTHER = "b" * 40


class History:
    def __init__(self):
        self.reads = 0
        self.rows = []

    def read(self, sql, params):
        assert "pre-session-abort" in sql
        assert params["repo"]
        self.reads += 1
        return self.rows


def test_roster_reuses_query_but_rechecks_head_stage_and_cutoff(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_ROSTER_REVIEW_ABORT_CACHE", str(tmp_path / "roster.json"))
    now = int(datetime.now(UTC).timestamp())
    db = History()
    db.rows = [
        {"pr": 7, "head": HEAD, "created_at": now},
        {"pr": 7, "head": HEAD, "created_at": now - 1},
        {"pr": 9, "head": OTHER, "created_at": now},
        {"pr": 9, "head": OTHER, "created_at": now - ops.REVIEW_ABORT_LOOKBACK_SECONDS},
    ]
    for _ in range(12):
        assert ops._review_churn(db, REPO, {7: (HEAD, "factory:review")}) == {7}
        assert ops._review_churn(db, REPO, {7: (OTHER, "factory:review")}) == set()
        assert ops._review_churn(db, REPO, {7: (HEAD, "factory:ci")}) == set()
        assert ops._review_churn(db, REPO, {9: (OTHER, "factory:review")}) == set()
    assert db.reads == 1


def test_unset_expired_wrong_repo_or_malformed_cache_reads_live(tmp_path, monkeypatch):
    db = History()
    for _ in range(2):
        assert ops._review_abort_rows(db, REPO, 50) == []
    assert db.reads == 2
    path = tmp_path / "roster.json"
    monkeypatch.setenv("FACTORY_ROSTER_REVIEW_ABORT_CACHE", str(path))
    assert ops._review_abort_rows(db, REPO, 50) == []
    assert ops._review_abort_rows(db, REPO, 109) == []
    assert db.reads == 3
    assert ops._review_abort_rows(db, REPO, 110) == []
    assert ops._review_abort_rows(db, "acme/another", 110) == []
    path.write_text("partial")
    assert ops._review_abort_rows(db, REPO, 110) == []
    path.write_text(json.dumps({"repo": REPO, "at": 110, "rows": [{}]}))
    assert ops._review_abort_rows(db, REPO, 110) == []
    assert db.reads == 7


def test_failed_read_not_published(tmp_path, monkeypatch):
    path = tmp_path / "roster.json"
    monkeypatch.setenv("FACTORY_ROSTER_REVIEW_ABORT_CACHE", str(path))
    db = History()

    def failing(*args):
        raise RuntimeError("connection lost")

    monkeypatch.setattr(db, "read", failing)
    with pytest.raises(RuntimeError, match="connection lost"):
        ops._review_abort_rows(db, REPO, 0)
    assert not path.exists()
