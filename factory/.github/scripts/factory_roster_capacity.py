"""Provider/pool capacity-cooldown rows fetched once per roster pass.

``active_capacity_cooldowns`` re-read the active provider/pool backoff rows
on every exclusion snapshot: the dispatch pipeline filter, then per-assign
quota-source filters, then forced-model runs. When the roster job exports
``FACTORY_ROSTER_CAPACITY_CACHE`` in its private temp directory, the first
caller publishes the raw rows and later callers reuse them for at most
``TTL_SECONDS``, rechecking ``expires_at`` against their own clock per call
(the bucket/state conversion in ``factory_turso_backoff`` is unchanged and
runs per call).

The bound is the same 60 seconds the review-abort (#484), holds (#585),
exclusions (#587), metrics (#589), view (#600), daily-usage (#602) and
health (#603) roster caches use in this job. Capacity cooldowns feed
advisory exclusions, slot dropping and status display; eligibility reads
provider backoff rows with its own live query and lease acquisition never
loads through here, so staleness can only delay an advisory exclusion by
seconds. Without the env var every call reads the store live, exactly as
before.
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
ENV_VAR = "FACTORY_ROSTER_CAPACITY_CACHE"


def capacity_rows(
    db: core.Store, repo: str, now: float | None = None
) -> list[dict[str, Any]]:
    """Raw active provider/pool backoff rows, expiry rechecked at ``now``."""
    moment = time.time() if now is None else now

    def fetch() -> list[dict[str, Any]]:
        return db.read(
            "SELECT * FROM factory_backoff WHERE repo = :repo AND kind IN ('provider', 'pool')"
            " AND expires_at > unixepoch()",
            {"repo": repo},
        )

    rows = _load(repo, moment, fetch)
    return [row for row in rows if _after(row.get("expires_at"), moment)]


def _after(value: Any, now: float) -> bool:
    try:
        return value is not None and int(value) > now
    except (TypeError, ValueError):
        return False


def _valid(payload: Any) -> bool:
    return isinstance(payload, list) and all(
        isinstance(row, dict)
        and row.get("kind") in ("provider", "pool")
        and "source" in row
        and type(row.get("expires_at")) is int
        for row in payload
    )


def _load(
    repo: str, now: float, fetch: Callable[[], list[dict[str, Any]]]
) -> list[dict[str, Any]]:
    """The roster-cached payload when fresh and well-formed, else ``fetch()``."""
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


def _read(cache: Path, repo: str, now: float) -> list[dict[str, Any]] | None:
    try:
        saved = json.loads(cache.read_text())
        at = saved["at"]
        payload = saved["payload"]
        if (
            saved["repo"] == repo
            and type(at) in (int, float)
            and 0 <= now - at < TTL_SECONDS
            and _valid(payload)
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
