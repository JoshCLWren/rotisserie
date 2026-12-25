"""Read the same exact trusted plan keys for split status and alerts."""

from __future__ import annotations

import os
from pathlib import Path

from rotisserie.factory_console import runtime


class InventoryUnavailable(RuntimeError):
    """The store cannot establish whether an accepted plan is recorded."""


def stored_plans(repo: str, parents: list[int]) -> set[int]:
    """Read exact trusted plan event keys, without initializing the schema."""
    if not parents:
        return set()
    libsql = runtime.module("factory_libsql")
    identity = runtime.module("factory_split_identity")
    if not libsql.configured():
        raise InventoryUnavailable("a readable factory store is required")
    # A read-only check must not create a new SQLite store by opening a missing file.
    if not os.environ.get(libsql.URL_ENV) and not Path(os.environ[libsql.FILE_ENV]).is_file():
        raise InventoryUnavailable("a readable factory store is required")
    ids = {f"split:plan:{number}": number for number in parents}
    marks, params = libsql.placeholders("pid", list(ids))
    rows = libsql.connect().read(
        f"SELECT event_id FROM factory_state_events WHERE {identity.PLAN}"
        f" AND event_id IN ({marks})",
        {"repo": repo, **params},
    )
    return {ids[row["event_id"]] for row in rows}
