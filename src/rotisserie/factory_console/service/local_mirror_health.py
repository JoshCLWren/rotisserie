"""Doctor-ready local mirror freshness evidence, never claim authority (#762)."""

from __future__ import annotations

import sqlite3
import stat
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from rotisserie.factory_console.service import local_claim_mirror


@dataclass(frozen=True)
class MirrorHealth:
    status: Literal["ok", "warn"]
    text: str


def inspect(path: Path, repository: str, *, now: int, max_age_seconds: int) -> MirrorHealth:
    """Read the explicitly supplied mirror without creating or repairing it.

    A fresh snapshot is display evidence only. It cannot attest that the live
    process is running or that the authority is reachable.
    """
    if not repository or max_age_seconds < 0:
        raise ValueError("Invalid mirror health parameters")
    try:
        if not stat.S_ISREG(path.stat().st_mode):
            return MirrorHealth("warn", "local mirror is unreadable")
    except FileNotFoundError:
        return MirrorHealth("warn", "local mirror is missing")
    except OSError:
        return MirrorHealth("warn", "local mirror is unreadable")
    try:
        with closing(
            sqlite3.connect(f"{path.absolute().as_uri()}?mode=ro", uri=True, timeout=0)
        ) as db:
            snapshot = local_claim_mirror.read(
                db, repository, now=now, max_age_seconds=max_age_seconds
            )
    except OSError, sqlite3.Error, ValueError:
        return MirrorHealth("warn", "local mirror is unreadable")
    if snapshot.captured_at is None:
        return MirrorHealth("warn", "local mirror has no snapshot for this repository")
    if snapshot.captured_at > now:
        return MirrorHealth("warn", "local mirror capture time is in the future")
    return MirrorHealth(
        "warn" if snapshot.stale else "ok",
        f"local mirror age {snapshot.age_seconds} seconds"
        + (" (stale)" if snapshot.stale else " (fresh)"),
    )
