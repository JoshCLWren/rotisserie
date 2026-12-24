"""Dated local mirror backups, never authority restoration (#762)."""

from __future__ import annotations

import fcntl
import os
import re
import shutil
import sqlite3
import stat
import tempfile
from contextlib import closing
from pathlib import Path

from rotisserie.factory_console.service.local_claim_mirror import _LOCAL_TABLES

_NAME = re.compile(r"mirror-[0-9]{12}\.sqlite")
_BACKUP_ID = 0x524D424B


def _validate_mirror(connection: sqlite3.Connection) -> None:
    tables = {
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND lower(name) NOT GLOB 'sqlite_*'"
        )
    }
    if tables != _LOCAL_TABLES:
        raise ValueError("Backup requires a complete local mirror database")
    if [tuple(row) for row in connection.execute("PRAGMA quick_check")] != [("ok",)]:
        raise ValueError("Mirror backup integrity check did not pass")


def _identity(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _directory_current(directory: Path, descriptor: int) -> None:
    try:
        actual = directory.stat(follow_symlinks=False)
    except FileNotFoundError as error:
        raise ValueError("Mirror backup directory disappeared") from error
    locked = os.fstat(descriptor)
    if actual.st_mode & 0o022:
        raise ValueError("Mirror backup directory must not be group- or world-writable")
    if (
        not stat.S_ISDIR(actual.st_mode)
        or (actual.st_dev, actual.st_ino) != (locked.st_dev, locked.st_ino)
        or actual.st_uid != os.getuid()
        or directory.resolve(strict=True) != directory
    ):
        raise ValueError("Mirror backup directory changed")


def _entry_current(descriptor: int, name: str, expected: os.stat_result) -> None:
    actual = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
    if _identity(actual) != _identity(expected) or actual.st_nlink != 1:
        raise ValueError(f"Mirror backup entry changed: {name}")


def _inventory(descriptor: int, staging: Path) -> dict[str, os.stat_result]:
    entries = {}
    for name in sorted(os.listdir(descriptor)):
        identity = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
        if (
            not _NAME.fullmatch(name)
            or not stat.S_ISREG(identity.st_mode)
            or identity.st_nlink != 1
        ):
            raise ValueError(f"Unexpected entry in dedicated mirror backup directory: {name}")
        # SQLite can canonicalize pathname aliases. Copy the opened regular
        # file into private staging so validation reads the locked directory's
        # actual bytes, without following an alias to a replacement directory.
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=descriptor)
        with os.fdopen(fd, "rb") as stream:
            if _identity(os.fstat(stream.fileno())) != _identity(identity):
                raise ValueError(f"Mirror backup entry changed: {name}")
            with staging.open("wb") as copy:
                shutil.copyfileobj(stream, copy)
        _entry_current(descriptor, name, identity)
        try:
            with closing(
                sqlite3.connect(staging.as_uri() + "?mode=ro&immutable=1", uri=True)
            ) as db:
                _validate_mirror(db)
                if db.execute("PRAGMA application_id").fetchone() != (_BACKUP_ID,):
                    raise ValueError(f"Unrecognized mirror backup: {name}")
        except sqlite3.Error as error:
            raise ValueError(f"Invalid mirror backup: {name}") from error
        entries[name] = identity
    return entries


def _publish(staging: Path, descriptor: int, name: str) -> None:
    temporary = f".{name}.partial"
    fd = os.open(
        temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=descriptor
    )
    try:
        with os.fdopen(fd, "wb") as destination, staging.open("rb") as source:
            shutil.copyfileobj(source, destination)
            destination.flush()
            os.fsync(destination.fileno())
        os.link(
            temporary, name, src_dir_fd=descriptor, dst_dir_fd=descriptor, follow_symlinks=False
        )
    finally:
        os.unlink(temporary, dir_fd=descriptor)
    os.fsync(descriptor)


def backup(
    source: sqlite3.Connection,
    directory: Path,
    *,
    timestamp: int,
    keep: int,
) -> Path:
    """Copy a consistent local snapshot and retain generated dated files.

    The caller must own the dedicated directory and not modify it externally.
    Cooperative backup writers take a directory lock. All destination changes
    are relative to that locked descriptor; a replaced path never redirects
    publication or retention. No restore or authoritative store access.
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
    for _, _, database in source.execute("PRAGMA database_list"):
        if database and Path(database).resolve().parent == directory:
            raise ValueError("Source database cannot be inside the backup directory")

    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _directory_current(directory, descriptor)
        final = f"mirror-{timestamp:012d}.sqlite"
        with tempfile.TemporaryDirectory(prefix="mirror-backup-") as workspace:
            staging = Path(workspace) / "inventory.sqlite"
            existing = _inventory(descriptor, staging)
            if existing and max(existing) >= final:
                raise ValueError("Mirror backup timestamp must be newer than existing backups")
            snapshot = Path(workspace) / "snapshot.sqlite"
            with closing(sqlite3.connect(snapshot)) as destination:
                source.backup(destination)
                _validate_mirror(destination)
                destination.execute(f"PRAGMA application_id={_BACKUP_ID}")
            _directory_current(directory, descriptor)
            if set(os.listdir(descriptor)) != set(existing):
                raise ValueError("Mirror backup directory contents changed")
            for name, identity in existing.items():
                _entry_current(descriptor, name, identity)
            _publish(snapshot, descriptor, final)
        _directory_current(directory, descriptor)
        for old in sorted([*existing, final])[:-keep]:
            _entry_current(descriptor, old, existing[old])
            os.unlink(old, dir_fd=descriptor)
        os.fsync(descriptor)
        _directory_current(directory, descriptor)
        return directory / final
    finally:
        os.close(descriptor)
