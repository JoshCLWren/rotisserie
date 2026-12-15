"""Model-health rows fetched once per roster pass, filtered per call.

Candidate health and the stats cooling list re-read every
``factory_model_health`` row (and the active provider backoffs) on every
invocation: the two Jev stats steps in a dispatch job, targeted
dispatch's candidate-health evidence, the recovery heartbeat view. When
the roster job exports ``FACTORY_ROSTER_HEALTH_CACHE`` in its private temp
directory, the first caller publishes the raw rows and later callers reuse
them for at most ``TTL_SECONDS``, recomputing every deadline filter from
the raw columns against their own clock.

The bound is the same 60 seconds the review-abort (#484), holds (#585),
exclusions (#587), metrics (#589), view (#600) and daily-usage (#602)
roster caches use in this job. Both consumers are advisory: candidate
health feeds ranking evidence for the unprivileged runner, and stats
cooling feeds Jev selection, which revalidates eligibility live; lease
acquisition reads health per-pair inside its own checks and never loads
through here. A row arriving after the fetch is invisible for at most the
TTL — pacing staleness only, bounded exactly like the sibling caches.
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
ENV_VAR = "FACTORY_ROSTER_HEALTH_CACHE"


def health_rows(
    db: core.Store, repo: str, now: float | None = None
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """All model-health rows plus provider backoffs still active at ``now``."""
    moment = time.time() if now is None else now

    def fetch() -> dict[str, Any]:
        models, providers = db.reads(
            [
                (
                    "SELECT source, model, status, last_outcome, cooldown_until,"
                    f" {end_sql()} AS cooldown_end, updated_at"
                    " FROM factory_model_health WHERE repo = :repo",
                    {"repo": repo},
                ),
                (
                    "SELECT source, outcome, expires_at, updated_at FROM factory_backoff"
                    " WHERE repo = :repo AND kind = 'provider' AND expires_at > unixepoch()",
                    {"repo": repo},
                ),
            ]
        )
        return {"models": models, "providers": providers}

    payload = _load(repo, moment, fetch)
    providers = [row for row in payload["providers"] if _after(row.get("expires_at"), moment)]
    return payload["models"], providers


def cooling_rows(
    db: core.Store, repo: str, now: float | None = None
) -> list[dict[str, Any]]:
    """Blocking health rows projected like the stats cooling read, earliest end first."""
    moment = time.time() if now is None else now
    models, _providers = health_rows(db, repo, moment)
    blocking = [
        {
            "source": row["source"],
            "model": row["model"],
            "status": row["status"],
            "cooldown_until": row["cooldown_end"],
        }
        for row in models
        # Exact old stats predicates for every status (no retired exception:
        # that lives in the candidate-health SQL, a different consumer):
        # cooldown_until > now AND end_sql() > now; NULL on either excludes.
        if row["status"] in ("retired", "unavailable", "cooling")
        and _after(row.get("cooldown_until"), moment)
        and _after(row.get("cooldown_end"), moment)
    ]
    # ORDER BY the clamped end ascending, SQLite NULLs first, stable within ties.
    return sorted(
        blocking, key=lambda row: (row["cooldown_until"] is not None, row["cooldown_until"] or 0)
    )


def _after(value: Any, now: float) -> bool:
    try:
        return value is not None and int(value) > now
    except (TypeError, ValueError):
        return False


def _valid(payload: Any) -> bool:
    if not isinstance(payload, dict):
        return False
    models, providers = payload.get("models"), payload.get("providers")
    if not isinstance(models, list) or not isinstance(providers, list):
        return False
    return all(_model_row_ok(row) for row in models) and all(
        _provider_row_ok(row) for row in providers
    )


def _model_row_ok(row: Any) -> bool:
    return (
        isinstance(row, dict)
        and all(isinstance(row.get(key), str) for key in ("source", "model", "status"))
        and "last_outcome" in row
        and "updated_at" in row
        and _int_or_none(row.get("cooldown_until"))
        and _int_or_none(row.get("cooldown_end"))
    )


def _provider_row_ok(row: Any) -> bool:
    return (
        isinstance(row, dict)
        and isinstance(row.get("source"), str)
        and "outcome" in row
        and "updated_at" in row
        and type(row.get("expires_at")) is int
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
