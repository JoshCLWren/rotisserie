"""Local board-only lease projection and outbox (#762).

The input is a complete successful authoritative Claims read. An unavailable
read must not erase local rows. Nothing here admits, renews or releases a
claim: even a fresh snapshot is display evidence, not an admission authority.
This database is separate from the authoritative coordination store.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Literal

from rotisserie.factory_console.service.store_claims import Claims, Leases

_LOCAL_TABLES = {
    "mirror_claim_snapshot",
    "mirror_target_lease",
    "mirror_claim_outbox",
    "mirror_publication",
}
_FIELDS = ("claim_id", "worker", "operation", "expires_at", "active", "wip")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS mirror_claim_snapshot (
    repository TEXT PRIMARY KEY,
    captured_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS mirror_publication (
    repository TEXT PRIMARY KEY,
    captured_at INTEGER NOT NULL,
    stale INTEGER NOT NULL CHECK (stale IN (0, 1))
);
CREATE TABLE IF NOT EXISTS mirror_target_lease (
    repository TEXT NOT NULL,
    target INTEGER NOT NULL CHECK (target > 0),
    claim_id TEXT NOT NULL,
    worker TEXT NOT NULL,
    operation TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    active INTEGER NOT NULL CHECK (active IN (0, 1)),
    wip INTEGER NOT NULL CHECK (wip IN (0, 1)),
    PRIMARY KEY (repository, target)
);
CREATE TABLE IF NOT EXISTS mirror_claim_outbox (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    repository TEXT NOT NULL,
    target INTEGER NOT NULL,
    change TEXT NOT NULL CHECK (change IN ('insert', 'update', 'delete'))
);
CREATE INDEX IF NOT EXISTS mirror_claim_outbox_repository
    ON mirror_claim_outbox (repository, sequence);
CREATE TRIGGER IF NOT EXISTS mirror_claim_insert
AFTER INSERT ON mirror_target_lease BEGIN
    INSERT INTO mirror_claim_outbox(repository, target, change)
    VALUES(NEW.repository, NEW.target, 'insert');
END;
CREATE TRIGGER IF NOT EXISTS mirror_claim_change
AFTER UPDATE ON mirror_target_lease
WHEN OLD.claim_id IS NOT NEW.claim_id
  OR OLD.worker IS NOT NEW.worker
  OR OLD.operation IS NOT NEW.operation
  OR OLD.expires_at IS NOT NEW.expires_at
  OR OLD.active IS NOT NEW.active
  OR OLD.wip IS NOT NEW.wip
BEGIN
    INSERT INTO mirror_claim_outbox(repository, target, change)
    VALUES(NEW.repository, NEW.target, 'update');
END;
CREATE TRIGGER IF NOT EXISTS mirror_claim_delete
AFTER DELETE ON mirror_target_lease BEGIN
    INSERT INTO mirror_claim_outbox(repository, target, change)
    VALUES(OLD.repository, OLD.target, 'delete');
END;
"""


@dataclass(frozen=True)
class Change:
    target: int
    operation: str
    fields: tuple[str, ...]


@dataclass(frozen=True)
class Snapshot:
    """A dated display-only board projection, never permission to act."""

    captured_at: int | None
    age_seconds: int | None
    stale: bool
    leases: Leases


@dataclass(frozen=True)
class Publication:
    """One coalesced prefix of the local outbox and its matching display view."""

    repository: str
    through_sequence: int  # Zero when only display freshness changed.
    event_count: int
    snapshot: Snapshot


@dataclass(frozen=True)
class PublicationResult:
    status: Literal["idle", "retained", "published"]
    event_count: int


def _check_local(connection: sqlite3.Connection) -> None:
    tables = {
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
    }
    if tables - _LOCAL_TABLES:
        raise ValueError("Refuse to use a non-mirror database for local board claims")


def initialize(connection: sqlite3.Connection) -> None:
    """Create only local projection tables; reject a pre-existing store database."""
    if connection.in_transaction:
        raise ValueError("Mirror initialization requires its own connection transaction")
    _check_local(connection)
    connection.executescript(_SCHEMA)


@contextmanager
def _transaction(connection: sqlite3.Connection, *, write: bool) -> Iterator[None]:
    if connection.in_transaction:
        raise ValueError("Mirror operations require their own connection transaction")
    _check_local(connection)
    connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
    try:
        yield
        connection.execute("COMMIT")
    except BaseException as error:
        # SQLITE_BUSY at COMMIT can leave this transaction active. Also
        # handle statement failures that already rolled it back themselves.
        try:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
        except BaseException as rollback_error:
            error.add_note(f"Mirror rollback failed ({type(rollback_error).__name__})")
        raise


def _decode(row: tuple[object, ...]) -> dict[str, object]:
    return dict(zip(_FIELDS, (*row[:4], bool(row[4]), bool(row[5])), strict=True))


def _leases(connection: sqlite3.Connection, repository: str) -> Leases:
    return {
        int(row[0]): _decode(tuple(row[1:]))
        for row in connection.execute(
            """SELECT target, claim_id, worker, operation, expires_at, active, wip
               FROM mirror_target_lease WHERE repository=? ORDER BY target""",
            (repository,),
        )
    }


def _capture_time(connection: sqlite3.Connection, repository: str) -> int | None:
    result = connection.execute(
        "SELECT captured_at FROM mirror_claim_snapshot WHERE repository=?", (repository,)
    ).fetchone()
    if result is None:
        return None
    captured_at = result[0]
    if type(captured_at) is not int or captured_at <= 0:
        raise ValueError("Invalid mirror capture time")
    return captured_at


def _validate(leases: Leases) -> None:
    for target, data in leases.items():
        if type(target) is not int or target <= 0 or set(data) != set(_FIELDS):
            raise ValueError("Invalid target lease snapshot")
        # The store leaves `worker` NULL for outside agents and `operation` NULL
        # for factory workers. Both reach here as "", so only require a string.
        if any(not isinstance(data[k], str) for k in _FIELDS[:4]) or not (
            data["claim_id"] and data["expires_at"]
        ):
            raise ValueError("Invalid target lease identity")
        if any(type(data[key]) is not bool for key in _FIELDS[4:]):
            raise ValueError("Invalid target lease flags")


def reconcile(
    connection: sqlite3.Connection,
    repository: str,
    claims: Claims,
    *,
    captured_at: int,
) -> tuple[Change, ...]:
    """Replace only this repository's local projection from a complete authority read.

    The caller timestamps the successful read, not the reconciliation. Old
    snapshots cannot overwrite a newer one. Each changed target records an
    outbox row in the same transaction. Do not pass an empty successful Claims
    value as a substitute for an unavailable or partial authoritative read.
    """
    if claims.problem:
        raise ValueError("Cannot reconcile from an unavailable claim snapshot")
    if not repository or type(captured_at) is not int or captured_at <= 0:
        raise ValueError("Invalid claim snapshot identity or time")
    _validate(claims.leases)
    with _transaction(connection, write=True):
        previous = _capture_time(connection, repository)
        if previous is not None and captured_at < previous:
            raise ValueError("Cannot reconcile from an older claim snapshot")
        local = _leases(connection, repository)
        if previous == captured_at and local != claims.leases:
            raise ValueError(
                "Equal-time claim snapshots disagree; obtain a newer authoritative read"
            )
        changes: list[Change] = []
        for target in sorted(local.keys() - claims.leases.keys()):
            connection.execute(
                "DELETE FROM mirror_target_lease WHERE repository=? AND target=?",
                (repository, target),
            )
            changes.append(Change(target, "delete", _FIELDS))
        for target, wanted in sorted(claims.leases.items()):
            old = local.get(target)
            different = tuple(key for key in _FIELDS if old is None or old[key] != wanted[key])
            if not different:
                continue
            connection.execute(
                """INSERT INTO mirror_target_lease
                     (repository, target, claim_id, worker, operation, expires_at, active, wip)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(repository,target) DO UPDATE SET
                     claim_id=excluded.claim_id, worker=excluded.worker,
                     operation=excluded.operation, expires_at=excluded.expires_at,
                     active=excluded.active, wip=excluded.wip""",
                (repository, target, *(wanted[key] for key in _FIELDS)),
            )
            changes.append(Change(target, "insert" if old is None else "update", different))
        connection.execute(
            """INSERT INTO mirror_claim_snapshot(repository,captured_at) VALUES (?,?)
               ON CONFLICT(repository) DO UPDATE SET captured_at=excluded.captured_at""",
            (repository, captured_at),
        )
    return tuple(changes)


def _age(captured: int, now: int, max_age_seconds: int) -> tuple[int, bool]:
    age = now - captured
    return max(0, age), not 0 <= age <= max_age_seconds


def _snapshot(
    connection: sqlite3.Connection, repository: str, *, now: int, max_age_seconds: int
) -> Snapshot:
    if max_age_seconds < 0:
        raise ValueError("Invalid mirror age bound")
    captured = _capture_time(connection, repository)
    leases = _leases(connection, repository)
    if captured is None:
        return Snapshot(None, None, True, {})
    age, stale = _age(captured, now, max_age_seconds)
    return Snapshot(captured, age, stale, leases)


def read(
    connection: sqlite3.Connection, repository: str, *, now: int, max_age_seconds: int
) -> Snapshot:
    """Read a consistent local view; missing and time-skewed views are stale."""
    with _transaction(connection, write=False):
        return _snapshot(connection, repository, now=now, max_age_seconds=max_age_seconds)


def publish_pending(
    connection: sqlite3.Connection,
    repository: str,
    *,
    now: int,
    max_age_seconds: int,
    publish: Callable[[Publication], bool],
) -> PublicationResult:
    """Drain one burst through an injected display-only publication transport.

    A caller must serialize publications for a repository (the future live
    process lock). Read the high-water mark and display snapshot together, then
    release the SQLite transaction before calling the transport. Only a positive
    publication receipt acknowledges the captured prefix; later trigger events
    remain pending. A changed capture or stale boundary is published even without
    a lease event; an unchanging stale display is not republished on every poll.
    Failures, including lost receipts or local ack errors, leave
    the prefix for at-least-once retry. The transport must tolerate repeats and
    preserve its existing stale-publication guard. No claim admission occurs.
    """
    if not repository or max_age_seconds < 0:
        raise ValueError("Invalid mirror publication repository or age bound")
    with _transaction(connection, write=False):
        sequence, count = connection.execute(
            "SELECT MAX(sequence), COUNT(*) FROM mirror_claim_outbox WHERE repository=?",
            (repository,),
        ).fetchone()
        captured = _capture_time(connection, repository)
        if captured is None:
            if count:
                raise ValueError("Outbox requires a dated mirror snapshot")
            return PublicationResult("idle", 0)
        age, stale = _age(captured, now, max_age_seconds)
        acknowledged = connection.execute(
            "SELECT captured_at, stale FROM mirror_publication WHERE repository=?", (repository,)
        ).fetchone()
        if not count and acknowledged is not None and tuple(acknowledged) == (captured, stale):
            return PublicationResult("idle", 0)
        snapshot = Snapshot(captured, age, stale, _leases(connection, repository))
        batch = Publication(repository, int(sequence or 0), int(count), snapshot)

    if publish(batch) is not True:
        return PublicationResult("retained", batch.event_count)
    with _transaction(connection, write=True):
        connection.execute(
            "DELETE FROM mirror_claim_outbox WHERE repository=? AND sequence<=?",
            (batch.repository, batch.through_sequence),
        )
        connection.execute(
            """INSERT INTO mirror_publication(repository, captured_at, stale) VALUES (?, ?, ?)
               ON CONFLICT(repository) DO UPDATE SET captured_at=excluded.captured_at,
                                                     stale=excluded.stale""",
            (repository, captured, stale),
        )
    return PublicationResult("published", batch.event_count)
