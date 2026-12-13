#!/usr/bin/env python3
"""Publish per-model availability without exposing the store to an operator.

Reads the same ``factory_model_health`` rows the dispatcher uses. A capacity
cooldown keeps its stored end (``factory_health_cooldown``). A refusal whose
probe returned no duration is health ``unknown`` with no cooldown and a basis
suffix in ``last_outcome`` (``provider_quota:unknown``, ``:blocked`` and so on).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import factory_turso_core as core
from factory_health_cooldown import end_sql

CAPACITY = ("provider_quota", "provider_throttle")


def _when(epoch: Any) -> datetime | None:
    return None if epoch is None else datetime.fromtimestamp(int(epoch), UTC)


def _basis(outcome: str) -> str:
    _kind, _, basis = outcome.partition(":")
    return basis or ("header" if outcome in CAPACITY else "")


def read_availability(db: Any, repo: str) -> dict[tuple[str, str], dict[str, Any]]:
    """Every model with an active boundary or an unknown-basis capacity record."""
    rows = db.read(
        f"SELECT source, model, status, last_outcome, {end_sql()} AS cooldown_until"
        " FROM factory_model_health WHERE repo = :repo AND ("
        " (status IN ('cooling', 'unavailable') AND cooldown_until > unixepoch()"
        f" AND {end_sql()} > unixepoch())"
        " OR last_outcome LIKE 'provider\\_%:%' ESCAPE '\\'"
        " )",
        {"repo": repo},
    )
    found: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        outcome = str(row.get("last_outcome") or "")
        until = _when(row.get("cooldown_until"))
        found[(str(row["source"]), str(row["model"]))] = {
            "status": str(row.get("status") or "unknown"),
            "available_after": until.isoformat() if until else None,
            "basis": _basis(outcome),
            "outcome": outcome,
        }
    return found


def export_model_availability(repo: str) -> dict[str, Any]:
    """The published stat block: source -> model -> boundary, basis and status."""
    if not core.enabled():
        raise RuntimeError("model availability needs the trusted factory store")
    found = read_availability(core.store(), repo)
    sources: dict[str, dict[str, dict[str, Any]]] = {}
    for (source, model), row in sorted(found.items()):
        sources.setdefault(source, {})[model] = row
    return {
        "schema_version": 1,
        "generated_at": datetime.now(UTC).isoformat(),
        "sources": sources,
    }


def attach_to_backoffs(
    providers: dict[str, dict[str, Any]], db: Any, repo: str
) -> dict[str, dict[str, Any]]:
    """Add unknown-basis rows and each known basis to ``export_backoffs`` output."""
    found = read_availability(db, repo)
    from factory_quota_reset import policy

    for (source, model), row in found.items():
        bucket = providers.get(source)
        if bucket is None:
            rule = policy(source)
            bucket = providers.setdefault(
                source,
                {
                    "health": [],
                    "fibonacci": [],
                    "kept_hot": [],
                    "capacity": [],
                    "reset_policy": f"{rule.period} {rule.scope}",
                    "probe": rule.probe,
                },
            )
        for health in bucket.get("health", []):
            if health.get("model") == model and not health.get("basis"):
                health["basis"] = row["basis"]
        if row["available_after"] is None:
            bucket.setdefault("availability", []).append(
                {
                    "model": model,
                    "status": row["status"],
                    "outcome": row["outcome"],
                    "basis": row["basis"],
                    "until": None,
                }
            )
    return providers
