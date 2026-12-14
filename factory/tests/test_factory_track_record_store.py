"""Track-record decisions read the store when consulted; the snapshot never overrides it.

A stale or missing published snapshot must neither grant a model the
store proves bad nor hide capacity the store grants, and an unreadable
consulted store fails closed. The snapshot fallback exists only where
no store can be read in-process (run-job advisory picks), and there
its age is named.
"""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".github" / "scripts"))

import factory_model_track_record as track  # noqa: E402
import factory_track_record_cooldown as cooldown  # noqa: E402
from factory_snapshot_age import UNKNOWN_AGE  # noqa: E402
from factory_track_record_store import TrackRecordUnavailable  # noqa: E402

from tests import turso_support as support  # noqa: E402

SOURCE = "nvidia"
GOOD = "lab/good"
BAD = "lab/bad"


def seed_events(db, repo: str, counts: dict[str, tuple[int, int]]) -> None:
    """Worker terminal events three days ago: (completed, failed) per model."""
    insert = (
        "INSERT INTO factory_state_events (repo, origin, event_type, subject_type,"
        " source, model, outcome_class, created_at, detail)"
        " VALUES (:r, 'test', :t, 'worker', :s, :m, :o, unixepoch() - 259200,"
        ' \'{"delivery_outcome": "persisted", "action_kind": "implement"}\')'
    )
    statements = []
    for model, (completed, failed) in counts.items():
        statements += [
            (insert, {"r": repo, "t": "worker_completed", "s": SOURCE, "m": model, "o": "success"})
        ] * completed
        statements += [
            (
                insert,
                {"r": repo, "t": "worker_failed", "s": SOURCE, "m": model, "o": "work_failure"},
            )
        ] * failed
    if statements:
        db.batch(statements)


def snapshot_file(tmp_path: Path, rows: dict[str, tuple[int, int]], *, age_days: int = 0) -> Path:
    stamp = (datetime.now(UTC) - timedelta(days=age_days)).isoformat()
    path = tmp_path / "snapshot.json"
    path.write_text(
        json.dumps(
            {
                "generated_at": stamp,
                "models": [
                    {
                        "source": SOURCE,
                        "model": model,
                        "windows": {
                            "7d": {
                                "runs": done + failed,
                                "completed": done,
                                "delivered": done,
                                "failed": failed,
                                "idle": 0,
                                "failures": {"work_failure": failed},
                            }
                        },
                    }
                    for model, (done, failed) in rows.items()
                ],
            }
        ),
        encoding="utf-8",
    )
    return path


@pytest.fixture
def store_env(tmp_path, monkeypatch):
    with support.bound("file", tmp_path / "state.sqlite", monkeypatch) as (db, repo):
        monkeypatch.setenv("GITHUB_REPOSITORY", repo)
        monkeypatch.setenv(track.KIND_ENV, "implement")
        yield db, repo, tmp_path


def test_store_proven_bad_overrides_a_snapshot_grant(store_env, monkeypatch) -> None:
    db, repo, tmp_path = store_env
    seed_events(db, repo, {GOOD: (30, 10), BAD: (0, 14)})
    # The published snapshot says the opposite: BAD looks proven, GOOD bad.
    monkeypatch.setenv(track.FILE_ENV, str(snapshot_file(tmp_path, {GOOD: (0, 14), BAD: (30, 10)})))
    assert track.proven_bad(SOURCE, [GOOD, BAD]) == {BAD}
    picked = {track.pick(SOURCE, [GOOD, BAD], f"seed-{n}")[0] for n in range(60)}
    assert picked == {GOOD}


def test_store_grant_overrides_a_snapshot_deny(store_env, monkeypatch) -> None:
    db, repo, tmp_path = store_env
    seed_events(db, repo, {GOOD: (30, 10), BAD: (0, 14)})
    monkeypatch.setenv(
        track.FILE_ENV, str(snapshot_file(tmp_path, {GOOD: (30, 10), BAD: (0, 14)}, age_days=3))
    )
    picked = {track.pick(SOURCE, [GOOD, BAD], f"seed-{n}")[0] for n in range(200)}
    assert GOOD in picked and BAD not in picked
    reason = track.pick(SOURCE, [GOOD, BAD], "seed-1")[1]
    assert "snapshot age" not in reason


def test_a_store_change_after_an_early_read_denies_the_next_decision(store_env) -> None:
    db, repo, _tmp_path = store_env
    flip = "lab/flip"
    seed_events(db, repo, {flip: (3, 7)})
    # Prime an in-process read: 3 of 10 is not proven bad, so the pick grants it.
    assert track.proven_bad(SOURCE, [flip]) == set()
    assert track.pick(SOURCE, [flip], "seed-1")[0] == flip
    # The store moves in the same process: 3 of 70 is proven bad, so the
    # next decision must deny instead of reusing the earlier records.
    seed_events(db, repo, {flip: (0, 60)})
    assert track.proven_bad(SOURCE, [flip]) == {flip}
    with pytest.raises(track.NoUsableModelError):
        track.pick(SOURCE, [flip], "seed-1")


def test_an_unreadable_consulted_store_fails_closed(store_env, monkeypatch) -> None:
    db, repo, _tmp_path = store_env
    seed_events(db, repo, {GOOD: (30, 10)})
    exports = pytest.importorskip("factory_turso_exports")

    def broken(_repo: str):
        raise RuntimeError("store is down")

    monkeypatch.setattr(exports, "export_reliability", broken)
    with pytest.raises(TrackRecordUnavailable):
        track.records()
    with pytest.raises(TrackRecordUnavailable):
        track.pick(SOURCE, [GOOD], "seed-1")
    # Cooldown relief is a grant too: no relief when the store is unreadable.
    assert cooldown.heat(SOURCE, GOOD, "work_failure") is None


def test_snapshot_age_seconds_reads_the_file_stamp(store_env, monkeypatch) -> None:
    _db, _repo, tmp_path = store_env
    path = snapshot_file(tmp_path, {GOOD: (1, 1)}, age_days=0)
    data = json.loads(path.read_text(encoding="utf-8"))
    stamp = (datetime.now(UTC) - timedelta(hours=2)).isoformat()
    data["counts_generated_at"] = stamp
    path.write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setenv(track.FILE_ENV, str(path))
    age = track.snapshot_age_seconds()
    assert 7195 <= age <= 7205
    monkeypatch.setenv(track.FILE_ENV, str(tmp_path / "missing.json"))
    assert track.snapshot_age_seconds() == UNKNOWN_AGE


def test_fallback_pick_reason_names_the_snapshot_age(tmp_path, monkeypatch) -> None:
    # No store usable in this process: advisory snapshot fallback, aged visibly.
    monkeypatch.delenv("FACTORY_STATE_SQLITE", raising=False)
    monkeypatch.delenv("FACTORY_TURSO_TOKEN_FILE", raising=False)
    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
    monkeypatch.setenv(track.KIND_ENV, "implement")
    path = snapshot_file(tmp_path, {GOOD: (30, 10)})
    monkeypatch.setenv(track.FILE_ENV, str(path))
    _model, reason = track.pick(SOURCE, [GOOD], "seed-1")
    assert "track record: 30 of 40" in reason
    assert "snapshot age" in reason
