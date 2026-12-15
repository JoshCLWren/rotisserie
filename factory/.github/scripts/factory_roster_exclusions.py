"""Model-exclusion rows fetched once per roster pass, filtered per call.

``export_model_exclusions`` re-read the blocking ``factory_model_health``
rows and the active model backoffs for every worker decision in a roster
pass (the pipeline filter, then per-assign quota-source filters). The
dispatcher runs one ``assign`` process per worker, so an in-process memo
cannot span the pass. When the trusted roster step exports
``FACTORY_ROSTER_EXCLUSIONS_CACHE`` in its private temp directory, the first
caller publishes the raw rows and later workers reuse them for at most
``TTL_SECONDS``.

The bound is the same 60 seconds the review-abort cache (#484) and the
advisory holds cache (#585) already use in this step: health cooldowns and
backoff expiries are minutes-to-hours long, and every consumer recomputes
its deadline filter from the raw rows on each call. This snapshot feeds
advisory exclusions and slot dropping only — the lease acquisition batch
rechecks eligibility and capacity live, and the exact-model override pair
read in ``factory_turso_exports._exclusions`` never loads through here.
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
from factory_health_cooldown import end_sql

TTL_SECONDS = 60
ENV_VAR = "FACTORY_ROSTER_EXCLUSIONS_CACHE"


def exclusion_rows(
    db: core.Store, repo: str, now: float | None = None
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Blocking health rows and active model backoffs, expiry-filtered at ``now``."""
    moment = int(time.time()) if now is None else int(now)

    def fetch() -> dict[str, Any]:
        health, backoffs = db.reads(
            [
                (
                    "SELECT source, model, status, last_outcome, cooldown_until,"
                    f" {end_sql()} AS cooldown_end FROM factory_model_health"
                    " INDEXED BY idx_factory_model_health_blocking WHERE repo = :repo"
                    " AND status IN ('retired', 'unavailable', 'cooling')"
                    " AND (status = 'retired' OR factory_model_health.cooldown_until > unixepoch()"
                    f" AND {end_sql()} > unixepoch())",
                    {"repo": repo},
                ),
                (
                    "SELECT * FROM factory_backoff WHERE repo = :repo AND kind = 'model'"
                    " AND expires_at > unixepoch()",
                    {"repo": repo},
                ),
            ]
        )
        return {"health": health, "backoffs": backoffs}

    payload = _load(repo, moment, fetch)
    health = [row for row in payload["health"] if _blocking(row, moment)]
    backoffs = [row for row in payload["backoffs"] if _after(row.get("expires_at"), moment)]
    return health, backoffs


def _blocking(row: dict[str, Any], now: int) -> bool:
    """The SQL inclusion rule, recomputed against the caller's clock."""
    if row.get("status") == "retired":
        return True
    return _after(row.get("cooldown_until"), now) and _after(row.get("cooldown_end"), now)


def _after(value: Any, now: int) -> bool:
    try:
        return value is not None and int(value) > now
    except (TypeError, ValueError):
        return False


def _valid(payload: Any) -> bool:
    if not isinstance(payload, dict):
        return False
    health, backoffs = payload.get("health"), payload.get("backoffs")
    if not isinstance(health, list) or not isinstance(backoffs, list):
        return False
    return all(_health_row_ok(row) for row in health) and all(
        _backoff_row_ok(row) for row in backoffs
    )


def _health_row_ok(row: Any) -> bool:
    return (
        isinstance(row, dict)
        and all(isinstance(row.get(key), str) for key in ("source", "model", "status"))
        and "last_outcome" in row
        and _int_or_none(row.get("cooldown_until"))
        and _int_or_none(row.get("cooldown_end"))
    )


def _backoff_row_ok(row: Any) -> bool:
    return (
        isinstance(row, dict)
        and type(row.get("expires_at")) is int
        and "updated_at" in row
    )


def _int_or_none(value: Any) -> bool:
    return value is None or type(value) is int


def _load(
    repo: str, now: float, fetch: Callable[[], dict[str, Any]]
) -> dict[str, Any]:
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
