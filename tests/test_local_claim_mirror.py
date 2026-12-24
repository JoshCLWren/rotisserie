"""Local-only #762 outbox and reconciliation; no network or store tokens."""

from __future__ import annotations

import importlib
import sqlite3
from pathlib import Path

import pytest

from rotisserie.factory_console import runtime
from rotisserie.factory_console.service import local_claim_mirror as mirror
from rotisserie.factory_console.service.store_claims import Claims, target_leases

REPO = "acme/comics"


def snapshot(*numbers: int, worker: str = "astra", repo: str = REPO) -> Claims:
    return Claims(
        target_leases(
            repo,
            [
                {
                    "key": f"factory-lease-v1:{repo}:target:{n}",
                    "claim_id": f"lease-{n}",
                    "worker": worker,
                    "operation": "external:review",
                    "expires_at": "2026-12-24T00:00:00Z",
                    "active": True,
                    "wip": False,
                }
                for n in numbers
            ],
        )
    )


def events(db: sqlite3.Connection, repo: str = REPO) -> list[tuple[int, str]]:
    return db.execute(
        "SELECT target, change FROM mirror_claim_outbox WHERE repository=? ORDER BY sequence",
        (repo,),
    ).fetchall()


def test_reconcile_atomically_reports_changes_and_only_changed_rows_trigger_outbox() -> None:
    with sqlite3.connect(":memory:") as db:
        mirror.initialize(db)
        assert mirror.read(db, REPO, now=101, max_age_seconds=10).stale
        assert [
            c.operation for c in mirror.reconcile(db, REPO, snapshot(1, 2), captured_at=100)
        ] == ["insert", "insert"]
        assert mirror.reconcile(db, REPO, snapshot(1, 2), captured_at=101) == ()
        assert events(db) == [(1, "insert"), (2, "insert")]
        changes = mirror.reconcile(db, REPO, snapshot(2, 3, worker="other"), captured_at=102)
        assert [(c.target, c.operation) for c in changes] == [
            (1, "delete"),
            (2, "update"),
            (3, "insert"),
        ]
        assert changes[1].fields == ("worker",)
        assert events(db) == [
            (1, "insert"),
            (2, "insert"),
            (1, "delete"),
            (2, "update"),
            (3, "insert"),
        ]
        read = mirror.read(db, REPO, now=103, max_age_seconds=10)
        assert not read.stale and read.age_seconds == 1
        assert read.leases == snapshot(2, 3, worker="other").leases


def test_unavailable_and_older_snapshots_do_not_clear_local_copy() -> None:
    with sqlite3.connect(":memory:") as db:
        mirror.initialize(db)
        mirror.reconcile(db, REPO, snapshot(1), captured_at=100)
        with pytest.raises(ValueError, match="unavailable"):
            mirror.reconcile(db, REPO, Claims(problem="store unavailable"), captured_at=150)
        with pytest.raises(ValueError, match="older"):
            mirror.reconcile(db, REPO, snapshot(), captured_at=99)
        read = mirror.read(db, REPO, now=150, max_age_seconds=10)
        assert read.stale and read.age_seconds == 50 and read.leases == snapshot(1).leases
        assert mirror.read(db, REPO, now=99, max_age_seconds=10).stale
        assert events(db) == [(1, "insert")]


def test_repair_dirty_local_row_and_keep_other_repository_independent() -> None:
    with sqlite3.connect(":memory:") as db:
        mirror.initialize(db)
        mirror.reconcile(db, REPO, snapshot(1), captured_at=100)
        mirror.reconcile(db, "acme/other", snapshot(1, repo="acme/other"), captured_at=100)
        db.execute(
            "UPDATE mirror_target_lease SET worker='local-drift' WHERE repository=?", (REPO,)
        )
        db.commit()
        changes = mirror.reconcile(db, REPO, snapshot(1), captured_at=101)
        assert changes == (mirror.Change(1, "update", ("worker",)),)
        assert events(db, "acme/other") == [(1, "insert")]
        assert (
            mirror.read(db, "acme/other", now=101, max_age_seconds=10).leases
            == snapshot(1, repo="acme/other").leases
        )


def test_rejects_non_mirror_database_without_writing() -> None:
    with sqlite3.connect(":memory:") as db:
        db.execute("CREATE TABLE factory_ledger (key TEXT PRIMARY KEY)")
        with pytest.raises(ValueError, match="non-mirror"):
            mirror.initialize(db)
        assert db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == [
            ("factory_ledger",)
        ]


def test_failed_reconcile_rolls_back_all_rows_outbox_and_capture_time() -> None:
    with sqlite3.connect(":memory:") as db:
        mirror.initialize(db)
        mirror.reconcile(db, REPO, snapshot(1, 2), captured_at=100)
        db.execute("""
            CREATE TRIGGER reject_target_3 BEFORE INSERT ON mirror_target_lease
            WHEN NEW.target=3 BEGIN SELECT RAISE(ABORT, 'fixture failure'); END
        """)
        with pytest.raises(sqlite3.IntegrityError, match="fixture failure"):
            mirror.reconcile(db, REPO, snapshot(2, 3, worker="new"), captured_at=101)
        assert mirror.read(db, REPO, now=101, max_age_seconds=10) == mirror.Snapshot(
            100, 1, False, snapshot(1, 2).leases
        )
        assert events(db) == [(1, "insert"), (2, "insert")]


def test_equal_capture_time_cannot_overwrite_conflicting_projection() -> None:
    with sqlite3.connect(":memory:") as db:
        mirror.initialize(db)
        mirror.reconcile(db, REPO, snapshot(1), captured_at=100)
        assert mirror.reconcile(db, REPO, snapshot(1), captured_at=100) == ()
        with pytest.raises(ValueError, match="Equal-time"):
            mirror.reconcile(db, REPO, snapshot(2), captured_at=100)
        assert mirror.read(db, REPO, now=101, max_age_seconds=10).leases == snapshot(1).leases


def test_file_snapshot_and_outbox_survive_reopen_with_explicit_autocommit(tmp_path: Path) -> None:
    path = tmp_path / "mirror.sqlite"
    db = sqlite3.connect(path, autocommit=True)
    mirror.initialize(db)
    mirror.reconcile(db, REPO, snapshot(1), captured_at=100)
    assert not db.in_transaction
    db.close()
    db = sqlite3.connect(path, autocommit=True)
    assert mirror.read(db, REPO, now=120, max_age_seconds=10).stale
    assert mirror.read(db, REPO, now=120, max_age_seconds=10).leases == snapshot(1).leases
    assert events(db) == [(1, "insert")]
    assert not db.in_transaction
    db.close()


@pytest.mark.parametrize("explicit_autocommit", [True, False])
def test_busy_commit_rolls_back_snapshot_and_outbox_then_can_retry(
    tmp_path: Path,
    explicit_autocommit: bool,
) -> None:
    path = tmp_path / "busy.sqlite"
    connection = (
        sqlite3.connect(path, timeout=0, autocommit=True)
        if explicit_autocommit
        else sqlite3.connect(path, timeout=0)
    )
    with connection as writer:
        assert writer.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)
        mirror.initialize(writer)
        mirror.reconcile(writer, REPO, snapshot(1, 2), captured_at=100)
        with sqlite3.connect(path, timeout=0, autocommit=True) as reader:
            reader.execute("BEGIN")
            # Establish a shared read lock without blocking BEGIN IMMEDIATE.
            assert events(reader) == [(1, "insert"), (2, "insert")]
            statements: list[str] = []
            writer.set_trace_callback(statements.append)
            with pytest.raises(sqlite3.OperationalError) as failure:
                mirror.reconcile(writer, REPO, snapshot(2, 3, worker="new"), captured_at=101)
            assert failure.value.sqlite_errorcode == sqlite3.SQLITE_BUSY
            assert "COMMIT" in statements  # the error must be at commit, not BEGIN
            assert not writer.in_transaction
            assert mirror.read(writer, REPO, now=101, max_age_seconds=10) == mirror.Snapshot(
                100, 1, False, snapshot(1, 2).leases
            )
            assert events(writer) == [(1, "insert"), (2, "insert")]
            assert events(reader) == [(1, "insert"), (2, "insert")]
            reader.execute("ROLLBACK")
        # The same writer is reusable; no failed mutation leaks into the retry.
        assert [
            change.operation
            for change in mirror.reconcile(
                writer, REPO, snapshot(2, 3, worker="new"), captured_at=101
            )
        ] == ["delete", "update", "insert"]
        assert (
            mirror.read(writer, REPO, now=101, max_age_seconds=10).leases
            == snapshot(2, 3, worker="new").leases
        )
        assert events(writer) == [
            (1, "insert"),
            (2, "insert"),
            (1, "delete"),
            (2, "update"),
            (3, "insert"),
        ]
        assert not writer.in_transaction


def test_implicit_rollback_preserves_original_trigger_error() -> None:
    with sqlite3.connect(":memory:") as db:
        mirror.initialize(db)
        mirror.reconcile(db, REPO, snapshot(1), captured_at=100)
        db.execute(
            "CREATE TRIGGER rollback_target BEFORE INSERT ON mirror_target_lease "
            "WHEN NEW.target=2 BEGIN SELECT RAISE(ROLLBACK, 'original fixture failure'); END"
        )
        with pytest.raises(sqlite3.IntegrityError, match="original fixture failure"):
            mirror.reconcile(db, REPO, snapshot(2), captured_at=101)
        assert not db.in_transaction
        assert mirror.read(db, REPO, now=101, max_age_seconds=10).leases == snapshot(1).leases
        assert events(db) == [(1, "insert")]


@pytest.mark.parametrize(
    ("worker", "operation"),
    [(None, "external:owner/agent.x"), ("13", None)],
    ids=["outside-agent", "factory-worker"],
)
def test_real_store_lease_shapes_are_mirrored(worker: str | None, operation: str | None) -> None:
    runtime.module("factory_state_ledger")  # puts the runtime scripts on sys.path
    core = importlib.import_module("factory_turso_core")
    row = core.lease_row(
        {
            "lease_key": f"factory-lease-v1:{REPO}:target:7",
            "claim_id": "c",
            "worker": worker,
            "operation": operation,
            "wip": 0,
            "targets": "[7]",
            "expires_at": 1_798_000_000,
            "active": 1,
            "acquired_at": None,
            "detail": "{}",
        }
    )
    claims = Claims(target_leases(REPO, [row]))
    with sqlite3.connect(":memory:") as db:
        mirror.initialize(db)
        changes = mirror.reconcile(db, REPO, claims, captured_at=100)
        assert [(c.target, c.operation) for c in changes] == [(7, "insert")]
        leases = mirror.read(db, REPO, now=101, max_age_seconds=10).leases
        assert leases == claims.leases
        assert (leases[7]["worker"], leases[7]["operation"]) == (worker or "", operation or "")


@pytest.mark.parametrize(
    ("field", "value"),
    [("claim_id", ""), ("expires_at", ""), ("worker", None), ("operation", 7)],
)
def test_invalid_lease_identity_is_still_refused(field: str, value: object) -> None:
    claims = snapshot(1)
    claims.leases[1][field] = value
    with sqlite3.connect(":memory:") as db:
        mirror.initialize(db)
        with pytest.raises(ValueError, match="identity"):
            mirror.reconcile(db, REPO, claims, captured_at=100)
        assert mirror.read(db, REPO, now=101, max_age_seconds=10).leases == {}


def test_pending_publication_coalesces_trigger_burst_and_is_repo_scoped() -> None:
    with sqlite3.connect(":memory:") as db:
        mirror.initialize(db)
        published: list[mirror.Publication] = []

        def publish(batch: mirror.Publication) -> bool:
            published.append(batch)
            return True

        assert mirror.publish_pending(
            db, REPO, now=100, max_age_seconds=10, publish=publish
        ) == mirror.PublicationResult("idle", 0)
        assert published == []
        mirror.reconcile(db, REPO, snapshot(1, 2), captured_at=100)
        mirror.reconcile(db, "acme/other", snapshot(9, repo="acme/other"), captured_at=100)
        mirror.reconcile(db, REPO, snapshot(2, 3, worker="new"), captured_at=101)

        result = mirror.publish_pending(db, REPO, now=120, max_age_seconds=10, publish=publish)

        assert result == mirror.PublicationResult("published", 5)
        assert len(published) == 1
        batch = published[0]
        assert batch.repository == REPO and batch.event_count == 5
        assert batch.snapshot == mirror.Snapshot(101, 19, True, snapshot(2, 3, worker="new").leases)
        assert events(db) == []
        assert events(db, "acme/other") == [(9, "insert")]
        assert mirror.publish_pending(
            db, REPO, now=120, max_age_seconds=10, publish=publish
        ) == mirror.PublicationResult("idle", 0)
        assert len(published) == 1


def test_publication_refusal_and_exception_retain_prefix_for_retry() -> None:
    with sqlite3.connect(":memory:") as db:
        mirror.initialize(db)
        mirror.reconcile(db, REPO, snapshot(1), captured_at=100)
        initial = events(db)
        assert mirror.publish_pending(
            db, REPO, now=101, max_age_seconds=10, publish=lambda _: False
        ) == mirror.PublicationResult("retained", 1)
        assert events(db) == initial

        def lost_receipt(_batch: mirror.Publication) -> bool:
            raise OSError("publication receipt lost")

        with pytest.raises(OSError, match="receipt lost"):
            mirror.publish_pending(db, REPO, now=101, max_age_seconds=10, publish=lost_receipt)
        assert events(db) == initial
        assert mirror.publish_pending(
            db, REPO, now=101, max_age_seconds=10, publish=lambda _: True
        ) == mirror.PublicationResult("published", 1)
        assert events(db) == []


def test_reconcile_during_publication_keeps_newer_events_pending(tmp_path: Path) -> None:
    path = tmp_path / "concurrent.sqlite"
    with sqlite3.connect(path, timeout=0, autocommit=True) as db:
        mirror.initialize(db)
        mirror.reconcile(db, REPO, snapshot(1), captured_at=100)
        published: list[mirror.Publication] = []

        def publish(batch: mirror.Publication) -> bool:
            assert not db.in_transaction  # transport never holds a local read/write lock
            published.append(batch)
            with sqlite3.connect(path, timeout=0, autocommit=True) as writer:
                mirror.reconcile(writer, REPO, snapshot(2), captured_at=101)
            return True

        assert mirror.publish_pending(
            db, REPO, now=100, max_age_seconds=10, publish=publish
        ) == mirror.PublicationResult("published", 1)
        assert published[0].snapshot.leases == snapshot(1).leases
        assert events(db) == [(1, "delete"), (2, "insert")]

        def publish_next(batch: mirror.Publication) -> bool:
            published.append(batch)
            return True

        assert mirror.publish_pending(
            db, REPO, now=102, max_age_seconds=10, publish=publish_next
        ) == mirror.PublicationResult("published", 2)
        assert published[1].snapshot.leases == snapshot(2).leases
        assert published[1].through_sequence > published[0].through_sequence
        assert events(db) == []


def test_ack_failure_keeps_successful_publication_pending_for_at_least_once_retry() -> None:
    with sqlite3.connect(":memory:") as db:
        mirror.initialize(db)
        mirror.reconcile(db, REPO, snapshot(1), captured_at=100)
        db.execute("""
            CREATE TRIGGER reject_ack BEFORE DELETE ON mirror_claim_outbox
            BEGIN SELECT RAISE(ABORT, 'ack failed'); END
        """)
        published: list[mirror.Publication] = []

        def publish(batch: mirror.Publication) -> bool:
            published.append(batch)
            return True

        with pytest.raises(sqlite3.IntegrityError, match="ack failed"):
            mirror.publish_pending(db, REPO, now=101, max_age_seconds=10, publish=publish)
        assert events(db) == [(1, "insert")]
        assert not db.in_transaction
        db.execute("DROP TRIGGER reject_ack")
        assert mirror.publish_pending(
            db, REPO, now=101, max_age_seconds=10, publish=publish
        ) == mirror.PublicationResult("published", 1)
        assert len(published) == 2 and published[0] == published[1]
        assert events(db) == []
