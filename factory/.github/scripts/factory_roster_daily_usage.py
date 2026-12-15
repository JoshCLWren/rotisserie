"""Today's assignment rows fetched once per roster pass, counted per call.

``daily_usage`` aggregates today's ``worker_assigned`` events by source.
In one roster pass that aggregate ran in the pipeline budget filters and
again in every per-worker ``assign`` process (``budget_block_reason``), so
the same fleet-wide rows were re-read a dozen-plus times. The dispatcher
runs each assign as its own process, so an in-process memo cannot span the
pass. When the trusted roster step exports
``FACTORY_ROSTER_DAILY_USAGE_CACHE`` in its private temp directory, the
first caller publishes the raw ``(source, created_at)`` rows and later
callers reuse them for at most ``TTL_SECONDS``.

The bound is the same 60 seconds the review-abort cache (#484), the holds
cache (#585), the exclusions cache (#587) and the worker-metrics cache
(#589) use in this job's roster step. Sharing is advisory only: the
dispatch-cap stage and the source-budget skip are pre-claim pacing, and
the atomic claim batch revalidates the daily source cap and store daily
budget inside its guarded statement (``DAILY_CAP_GUARD`` /
``BUDGET_GUARD``), so a ≤60s-old snapshot can waste a dispatch attempt but
can never admit a worker beyond its cap. Counts are recomputed from the
raw rows against each caller's clock — the UTC day cutoff is re-derived
per call, exactly as the live SQL's ``start of day`` was — so a row shown
to a caller after midnight is filtered by that caller's day, not the
fetching caller's. Without the env var every call reads the store live,
exactly as before.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

import factory_turso_core as core

TTL_SECONDS = 60
ENV_VAR = "FACTORY_ROSTER_DAILY_USAGE_CACHE"
SECONDS_PER_DAY = 86400


def assignment_rows(
    db: core.Store, repo: str, now: float | None = None
) -> list[dict[str, Any]]:
    """Raw ``(source, created_at)`` rows for today's assignments in this repo."""

    def fetch() -> list[dict[str, Any]]:
        return db.read(
            "SELECT source, created_at FROM factory_state_events"
            " INDEXED BY idx_factory_events_type_time WHERE repo = :repo"
            " AND event_type = 'worker_assigned'"
            " AND created_at >= unixepoch('now', 'start of day')",
            {"repo": repo},
        )

    moment = time.time() if now is None else now
    return _load(repo, moment, fetch)


def daily_counts(
    rows: Iterable[dict[str, Any]], sources: Iterable[str], now: float
) -> dict[str, int]:
    """Per-source assignment counts for the UTC day containing ``now``."""
    cutoff = int(now) - int(now) % SECONDS_PER_DAY
    counts = dict.fromkeys(sources, 0)
    for row in rows:
        source = row.get("source")
        if source in counts and int(row["created_at"]) >= cutoff:
            counts[source] += 1
    return counts


def _valid(payload: Any) -> bool:
    return isinstance(payload, list) and all(
        isinstance(row, dict)
        and (row.get("source") is None or isinstance(row.get("source"), str))
        and type(row.get("created_at")) is int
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
