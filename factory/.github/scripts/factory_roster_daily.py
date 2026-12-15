"""Today's assignment counts fetched once per roster pass, projected per call.

``daily_usage`` re-ran the grouped count over today's ``worker_assigned``
events for every budgeted-source decision in a roster pass (the source
budget filter, the dispatch caps filter, and per-assign budget blocks).
When the trusted roster step exports ``FACTORY_ROSTER_DAILY_CACHE`` in its
private temp directory, the first caller publishes the raw per-source
counts and later callers reuse them for at most ``TTL_SECONDS``.

This is advisory pacing only: the lease acquisition batch recounts today's
assignments live in its ``DAILY_CAP_GUARD``/``BUDGET_GUARD`` SQL, so a
shared count can never spend past a daily cap — at most it offers an
assignment the batch then refuses. The bound is the same 60 seconds the
review-abort (#484), holds (#585), exclusions (#587), metrics (#589) and
view (#600) roster caches use in this step. The payload carries the UTC
day it was counted on and is reused only on that same day, so counts never
leak across the UTC midnight reset the SQL applies. Without the env var
every call reads the store live, exactly as before.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import factory_turso_core as core

TTL_SECONDS = 60
ENV_VAR = "FACTORY_ROSTER_DAILY_CACHE"


def daily_counts(db: core.Store, repo: str, now: float | None = None) -> dict[str, int]:
    """Assignments today per source, counted from today's events (all sources)."""
    moment = time.time() if now is None else now

    def fetch() -> dict[str, Any]:
        rows = db.read(
            "SELECT source, count(*) AS n FROM factory_state_events"
            " INDEXED BY idx_factory_events_type_time WHERE repo = :repo"
            " AND event_type = 'worker_assigned' AND created_at >= unixepoch('now', 'start of day')"
            " GROUP BY source",
            {"repo": repo},
        )
        return {
            "day": _day(moment),
            "counts": {str(row["source"]): int(row["n"]) for row in rows},
        }

    payload = _load(repo, moment, fetch)
    return dict(payload["counts"])


def _day(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%d")


def _valid(payload: Any) -> bool:
    if not isinstance(payload, dict) or not isinstance(payload.get("day"), str):
        return False
    counts = payload.get("counts")
    return isinstance(counts, dict) and all(
        isinstance(source, str) and type(count) is int for source, count in counts.items()
    )


def _load(
    repo: str, now: float, fetch: Callable[[], dict[str, Any]]
) -> dict[str, Any]:
    """The roster-cached payload when fresh, same-day and well-formed, else ``fetch()``."""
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


def _read(cache: Path, repo: str, now: float) -> dict[str, Any] | None:
    try:
        saved = json.loads(cache.read_text())
        at = saved["at"]
        payload = saved["payload"]
        if (
            saved["repo"] == repo
            and type(at) in (int, float)
            and 0 <= now - at < TTL_SECONDS
            and _valid(payload)
            and payload["day"] == _day(now)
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
