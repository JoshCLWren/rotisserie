"""Latest-per-worker event rows fetched once per roster pass, projected per call.

``export_view`` runs the recursive latest-per-worker SQL plus a full
candidate-health read on every invocation. The dispatcher jobs that invoke
it (targeted dispatch, completion signal, recovery) run as several trusted
processes in one job; when the job exports ``FACTORY_ROSTER_VIEW_CACHE`` in
its private temp directory, the first process publishes the raw latest rows
and later processes reuse them for at most ``TTL_SECONDS``, recomputing the
projection (and the health read, which stays live) per call.

The bound is the same 60 seconds the review-abort (#484), holds (#585),
exclusions (#587) and metrics (#589) roster caches use. Window exactness:
the SQL limits two rows per worker/group by ``created_at`` inside the
seven-day window, while the projection picks by observed time — so a
cached snapshot is reused only while every cached row is still inside the
caller's window; the moment a row crosses the seven-day boundary the next
call refetches live instead of projecting from a shortened group. Events
arriving after the fetch are absent for at most the TTL, the same bounded
staleness as the sibling caches; lease acquisition never reads this view.
Without the env var every call reads the store live, exactly as before.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import factory_turso_core as core

TTL_SECONDS = 60
WINDOW_SECONDS = 604800
ENV_VAR = "FACTORY_ROSTER_VIEW_CACHE"


def latest_rows(
    db: core.Store, repo: str, sql: str, origin: str, now: float | None = None
) -> list[dict[str, Any]]:
    """Raw latest-per-worker rows (``created_at`` still epoch int), window-exact per call."""
    moment = int(time.time()) if now is None else int(now)

    def fetch() -> list[dict[str, Any]]:
        return db.read(sql, {"repo": repo, "origin": origin})

    return _load(repo, moment, fetch)


def _valid(payload: Any) -> bool:
    return isinstance(payload, list) and all(
        isinstance(row, dict)
        and isinstance(row.get("event_type"), str)
        and "detail" in row
        and type(row.get("created_at")) is int
        for row in payload
    )


def _load(
    repo: str, now: int, fetch: Callable[[], list[dict[str, Any]]]
) -> list[dict[str, Any]]:
    """The roster-cached rows when fresh, in-window and well-formed, else ``fetch()``."""
    filename = os.environ.get(ENV_VAR)
    cache = Path(filename) if filename else None
    if cache is not None:
        saved = _read(cache, repo, now)
        if saved is not None:
            return saved
    payload = fetch()
    if cache is not None and _valid(payload):
        _publish(cache, {"at": now, "repo": repo, "payload": payload})
    return payload


def _read(cache: Path, repo: str, now: int) -> list[dict[str, Any]] | None:
    try:
        saved = json.loads(cache.read_text())
        at = saved["at"]
        payload = saved["payload"]
        if (
            saved["repo"] == repo
            and type(at) in (int, float)
            and 0 <= now - at < TTL_SECONDS
            and _valid(payload)
            and all(row["created_at"] > now - WINDOW_SECONDS for row in payload)
        ):
            return payload
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def _publish(cache: Path, envelope: dict[str, Any]) -> None:
    # No artifacts, database writes or inter-job sharing. Failures fall back
    # to normal live reads; never cache a failed read as an empty result.
    staging = cache.with_name(f"{cache.name}.tmp{os.getpid()}")
    try:
        staging.write_text(json.dumps(envelope))
        staging.replace(cache)
    except (OSError, ValueError, TypeError):
        try:
            staging.unlink(missing_ok=True)
        except OSError:
            pass
