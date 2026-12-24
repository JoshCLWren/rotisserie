"""Disposable SQLite tests for the local mirror backup/retention slice."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from rotisserie.factory_console.service import local_claim_mirror as mirror
from rotisserie.factory_console.service import local_mirror_backup as backups
from rotisserie.factory_console.service.local_mirror_backup import backup
from rotisserie.factory_console.service.store_claims import Claims


def test_backup_is_consistent_and_prunes_only_complete_old_mirrors(tmp_path: Path) -> None:
    directory = tmp_path / "backups"
    directory.mkdir(mode=0o700)
    with sqlite3.connect(":memory:") as db:
        mirror.initialize(db)
        for now in (100, 101, 102):
            claims = Claims(
                {
                    now: {
                        "claim_id": f"lease-{now}",
                        "worker": "astra",
                        "operation": "external:review",
                        "expires_at": "2026-12-24T00:00:00Z",
                        "active": True,
                        "wip": False,
                    }
                }
            )
            mirror.reconcile(db, "acme/repo", claims, captured_at=now)
            path = backup(db, directory, timestamp=now, keep=2)
            with sqlite3.connect(path) as saved:
                assert mirror.read(saved, "acme/repo", now=now, max_age_seconds=1) == (
                    mirror.read(db, "acme/repo", now=now, max_age_seconds=1)
                )
                assert saved.execute("SELECT * FROM mirror_claim_outbox").fetchall() == (
                    db.execute("SELECT * FROM mirror_claim_outbox").fetchall()
                )
        assert sorted(p.name for p in directory.iterdir()) == [
            "mirror-000000000101.sqlite",
            "mirror-000000000102.sqlite",
        ]
        assert path.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("kind", ["unknown", "corrupt", "symlink", "hardlink", "foreign-mirror"])
def test_unsafe_directory_refuses_without_mutation(tmp_path: Path, kind: str) -> None:
    directory = tmp_path / "backups"
    directory.mkdir(mode=0o700)
    outside = tmp_path / "outside"
    outside.write_text("do not delete")
    with sqlite3.connect(":memory:") as db:
        mirror.initialize(db)
        original = backup(db, directory, timestamp=100, keep=1)
        unexpected = directory / "mirror-000000000099.sqlite"
        if kind == "symlink":
            unexpected.symlink_to(outside)
        elif kind == "hardlink":
            unexpected.hardlink_to(outside)
        elif kind == "corrupt":
            unexpected.write_text("not sqlite")
        elif kind == "foreign-mirror":
            with sqlite3.connect(unexpected) as foreign:
                mirror.initialize(foreign)
        else:
            (directory / "unknown.txt").write_text("unknown")
        with pytest.raises(ValueError):
            backup(db, directory, timestamp=101, keep=1)
        assert original.exists()
        assert outside.read_text() == "do not delete"
        assert len(list(directory.iterdir())) == 2


def test_group_writable_directory_is_refused(tmp_path: Path) -> None:
    directory = tmp_path / "backups"
    directory.mkdir(mode=0o700)
    directory.chmod(0o775)
    with sqlite3.connect(":memory:") as db:
        mirror.initialize(db)
        with pytest.raises(ValueError, match="group- or world-writable"):
            backup(db, directory, timestamp=100, keep=1)
        assert list(directory.iterdir()) == []


def test_refuses_nonmirror_and_transaction(tmp_path: Path) -> None:
    with sqlite3.connect(":memory:") as db:
        db.execute("CREATE TABLE authoritative(key TEXT)")
        with pytest.raises(ValueError):
            backup(db, tmp_path, timestamp=100, keep=1)
        assert list(tmp_path.iterdir()) == []
    with sqlite3.connect(":memory:") as db:
        mirror.initialize(db)
        db.execute("BEGIN")
        with pytest.raises(ValueError):
            backup(db, tmp_path, timestamp=100, keep=1)
        assert db.in_transaction
        assert list(tmp_path.iterdir()) == []


def test_duplicate_timestamp_and_symlink_directory_are_refused(tmp_path: Path) -> None:
    directory = tmp_path / "backups"
    directory.mkdir(mode=0o700)
    alias = tmp_path / "alias"
    alias.symlink_to(directory)
    with sqlite3.connect(":memory:") as db:
        mirror.initialize(db)
        original = backup(db, directory, timestamp=100, keep=1)
        with pytest.raises(ValueError):
            backup(db, directory, timestamp=100, keep=1)
        with pytest.raises(ValueError):
            backup(db, alias, timestamp=101, keep=1)
        assert list(directory.iterdir()) == [original]


@pytest.mark.parametrize("row_factory", [None, sqlite3.Row])
def test_source_row_factories(tmp_path: Path, row_factory: type[sqlite3.Row] | None) -> None:
    with sqlite3.connect(":memory:") as db:
        mirror.initialize(db)
        db.row_factory = row_factory
        path = backup(db, tmp_path, timestamp=100, keep=1)
        assert path.is_file()


def test_lookalike_sqlite_prefix_nonmirror_refused(tmp_path: Path) -> None:
    with sqlite3.connect(":memory:") as db:
        mirror.initialize(db)
        db.execute("CREATE TABLE sqliteNotes (secret TEXT)")
        with pytest.raises(ValueError):
            backup(db, tmp_path, timestamp=100, keep=1)
        assert list(tmp_path.iterdir()) == []


def test_marked_backup_with_lookalike_table_is_not_pruned(tmp_path: Path) -> None:
    with sqlite3.connect(":memory:") as db:
        mirror.initialize(db)
        old = backup(db, tmp_path, timestamp=100, keep=1)
        with sqlite3.connect(old) as damaged:
            damaged.execute("CREATE TABLE sqliteNotes (secret TEXT)")
        with pytest.raises(ValueError):
            backup(db, tmp_path, timestamp=101, keep=1)
        assert list(tmp_path.iterdir()) == [old]


def test_replaced_directory_during_publication_does_not_touch_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "backups"
    directory.mkdir(mode=0o700)
    moved = tmp_path / "moved"
    with sqlite3.connect(":memory:") as db:
        mirror.initialize(db)
        original = backup(db, directory, timestamp=100, keep=1)
        publish = backups._publish

        def replaced(staging: Path, descriptor: int, name: str) -> None:
            directory.rename(moved)
            directory.mkdir(mode=0o700)
            (directory / original.name).write_text("never delete")
            publish(staging, descriptor, name)

        monkeypatch.setattr(backups, "_publish", replaced)
        with pytest.raises(ValueError, match="directory changed"):
            backup(db, directory, timestamp=101, keep=1)
        assert (directory / original.name).read_text() == "never delete"
        assert list(directory.iterdir()) == [directory / original.name]
        assert (moved / original.name).exists()
