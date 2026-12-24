"""Dated local mirror backups, never authority restoration (#762)."""

from __future__ import annotations

import fcntl
import os
import re
import sqlite3
import stat
from contextlib import closing
from pathlib import Path

from rotisserie.factory_console.service.local_claim_mirror import _LOCAL_TABLES

_NAME = re.compile(r"mirror-[0-9]{12}\.sqlite")
_BACKUP_ID = 0x524D424B  # RMBK; generated local mirror backup, never an authority store


def _validate_mirror(connection: sqlite3.Connection) -> None:
    tables = {
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
    }
    if tables != _LOCAL_TABLES:
        raise ValueError("Backup requires a complete local mirror database")
    if connection.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
        raise ValueError("Mirror backup integrity check did not pass")


def _inventory(directory: Path) -> list[Path]:
    paths = sorted(directory.iterdir())
    for path in paths:
        identity = path.lstat()
        if (
            not _NAME.fullmatch(path.name)
            or not stat.S_ISREG(identity.st_mode)
            or identity.st_nlink != 1
        ):
            raise ValueError(f"Unexpected entry in dedicated mirror backup directory: {path.name}")
        # Validate before deletion, never let a filename alone authorize retention.
        try:
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
                _validate_mirror(db)
                if db.execute("PRAGMA application_id").fetchone() != (_BACKUP_ID,):
                    raise ValueError(f"Unrecognized mirror backup: {path.name}")
        except sqlite3.Error as error:
            raise ValueError(f"Invalid mirror backup: {path.name}") from error
    return paths


def backup(
    source: sqlite3.Connection,
    directory: Path,
    *,
    timestamp: int,
    keep: int,
) -> Path:
    """Copy via SQLite's consistent backup API, then retain the newest dated files.

    The existing dedicated directory must be owned by the caller, with no
    unrelated entries or symlinks in its path. This operation never restores a
    database or contacts the authoritative store. The directory lock serializes
    cooperating backup writers; callers must not modify it externally.
    """
    if type(timestamp) is not int or not 0 < timestamp < 10**12:
        raise ValueError("Invalid mirror backup timestamp")
    if type(keep) is not int or keep < 1:
        raise ValueError("Mirror backup retention must be positive")
    if source.in_transaction:
        raise ValueError("Mirror backup requires no active source transaction")
    _validate_mirror(source)
    directory = directory.absolute()
    if directory.resolve(strict=True) != directory or not directory.is_dir():
        raise ValueError("Mirror backup directory must be an existing non-symlink directory")
    identity = directory.stat()
    if identity.st_uid != os.getuid() or identity.st_mode & 0o022:
        raise ValueError("Mirror backup directory must be owner-controlled")
    for _, _, database in source.execute("PRAGMA database_list"):
        if database and Path(database).resolve().parent == directory:
            raise ValueError("Source database cannot be inside the backup directory")

    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        existing = _inventory(directory)
        final = directory / f"mirror-{timestamp:012d}.sqlite"
        if existing and existing[-1].name >= final.name:
            raise ValueError("Mirror backup timestamp must be newer than existing backups")
        temporary = directory / f".{final.name}.partial"
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        try:
            with closing(sqlite3.connect(temporary)) as destination:
                source.backup(destination)
                _validate_mirror(destination)
                destination.execute(f"PRAGMA application_id={_BACKUP_ID}")
            with temporary.open("rb") as completed:
                os.fsync(completed.fileno())
            # Atomic, no-overwrite publication; interrupted partial files are
            # deliberately refused by future inventories rather than pruned.
            os.link(temporary, final, follow_symlinks=False)
        finally:
            temporary.unlink()
        os.fsync(descriptor)
        for old in (existing + [final])[:-keep]:
            old.unlink()
        os.fsync(descriptor)
        return final
    finally:
        os.close(descriptor)
