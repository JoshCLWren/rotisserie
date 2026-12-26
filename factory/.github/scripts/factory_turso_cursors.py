"""One-row cursors on the libSQL store: a watermark plus its compact state.

``advance`` never moves a cursor backwards, so a slower job cannot replace a
newer snapshot. ``claim_interval`` lets one job per interval run a periodic
sweep: the row's time moves inside the same statement that checks it.
"""

from __future__ import annotations

import json
import sys
from typing import Any

import factory_turso_core as core

TABLE = "factory_cursor"
PAUSE = "factory-paused"


def get(repo: str, name: str) -> tuple[int, dict[str, Any]] | None:
    rows = core.store().read(
        f"SELECT cursor_at, detail FROM {TABLE} WHERE repo = :repo AND name = :name",
        {"repo": repo, "name": name},
    )
    if not rows:
        return None
    detail = json.loads(rows[0]["detail"] or "{}")
    return int(rows[0]["cursor_at"]), detail if isinstance(detail, dict) else {}


def advance(repo: str, name: str, cursor_at: int, detail: dict[str, Any]) -> bool:
    """Store a newer watermark; False when the stored one is already as new."""
    found = core.store().batch(
        [
            (
                f"INSERT INTO {TABLE} (repo, name, cursor_at, updated_at, detail)"
                " VALUES (:repo, :name, :at, unixepoch(), :detail)"
                " ON CONFLICT (repo, name) DO UPDATE SET cursor_at = excluded.cursor_at,"
                " updated_at = excluded.updated_at, detail = excluded.detail"
                f" WHERE excluded.cursor_at > {TABLE}.cursor_at RETURNING cursor_at",
                {
                    "repo": repo,
                    "name": name,
                    "at": int(cursor_at),
                    "detail": json.dumps(detail, separators=(",", ":")),
                },
            )
        ]
    )
    return bool(found and found[0])


def clear(repo: str, name: str) -> None:
    core.store().batch(
        [
            (
                f"DELETE FROM {TABLE} WHERE repo = :repo AND name = :name",
                {"repo": repo, "name": name},
            )
        ]
    )


def paused(repo: str) -> dict[str, Any] | None:
    """The pause record, which every job that starts work must obey."""
    found = get(repo, PAUSE)
    return found[1] if found else None


def claim_interval(repo: str, name: str, seconds: int) -> bool:
    """True for the one caller that finds the cursor at least ``seconds`` old."""
    found = core.store().batch(
        [
            (
                f"INSERT INTO {TABLE} (repo, name, cursor_at, updated_at)"
                " VALUES (:repo, :name, unixepoch(), unixepoch())"
                " ON CONFLICT (repo, name) DO UPDATE SET cursor_at = excluded.cursor_at,"
                " updated_at = excluded.updated_at"
                f" WHERE {TABLE}.cursor_at <= unixepoch() - :seconds RETURNING cursor_at",
                {"repo": repo, "name": name, "seconds": int(seconds)},
            )
        ]
    )
    return bool(found and found[0])


def due(repo: str, name: str, seconds: int) -> bool:
    """``claim_interval`` that skips the pass when the store cannot answer."""
    try:
        return claim_interval(repo, name, seconds)
    except Exception as error:  # owner choice: an outage must not spend quota
        print(f"cadence check failed, skipping the pass: {error}", file=sys.stderr)
        return False


def main() -> int:
    repository, cursor, interval = sys.argv[1:4]
    print(f"run={'true' if due(repository, cursor, int(interval)) else 'false'}")
    return 0


if __name__ == "__main__":
    with __import__("contextlib").suppress(ImportError):
        __import__("factory_crash").install()
    raise SystemExit(main())
