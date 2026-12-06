"""One active provider/model pair per claim on the durable factory store.

Trusted preparation reserves pairs before a model job starts. The model job
never writes this table: it receives the ordered reserved pairs as a job output
and may run only those. A ``model`` of ``*`` is a source-wide reservation used
when the trusted job has no usable catalog for that source; it serializes the
whole source and therefore also satisfies the pair invariant.
"""

from __future__ import annotations

import json
from typing import Any

import factory_turso_core as core

SOURCE_WIDE = "*"


def reservation_key(repo: str, source: str, model: str) -> str:
    """Stable primary key for one repository/source/model reservation."""
    return json.dumps([repo, source, model], separators=(",", ":"), ensure_ascii=True)


def reserve_statement(
    repo: str,
    worker: str,
    claim_id: str,
    source: str,
    model: str,
    ttl: int,
    runtime_model: str = "",
) -> core.Statement:
    """Insert one active pair, or replace only an expired row with the same key.

    A source-wide row excludes every exact pair at the source, and an active
    source-wide row excludes any new exact pair. Exact pairs at one source do
    not exclude each other, which is the point of per-model reservations.
    """
    key = reservation_key(repo, source, model)
    sql = (
        "INSERT INTO factory_model_reservation"
        " (reservation_key, repo, source, model, runtime_model, claim_id, worker,"
        "  acquired_at, expires_at)"
        " SELECT :key, :repo, :source, :model, :runtime_model, :claim, :worker,"
        "        unixepoch(), unixepoch() + :ttl"
        " WHERE (:model = :source_wide"
        "        AND NOT EXISTS (SELECT 1 FROM factory_model_reservation"
        "                        WHERE repo = :repo AND source = :source"
        "                        AND expires_at > unixepoch()))"
        "    OR (:model <> :source_wide"
        "        AND NOT EXISTS (SELECT 1 FROM factory_model_reservation"
        "                        WHERE repo = :repo AND source = :source"
        "                        AND model = :source_wide"
        "                        AND expires_at > unixepoch()))"
        " ON CONFLICT(reservation_key) DO UPDATE SET"
        " runtime_model = excluded.runtime_model, claim_id = excluded.claim_id,"
        " worker = excluded.worker, acquired_at = excluded.acquired_at,"
        " expires_at = excluded.expires_at"
        " WHERE factory_model_reservation.expires_at <= unixepoch()"
        " RETURNING claim_id, expires_at"
    )
    return sql, {
        "key": key,
        "repo": repo,
        "source": source,
        "model": model,
        "runtime_model": "" if model == SOURCE_WIDE else (runtime_model or model),
        "source_wide": SOURCE_WIDE,
        "claim": claim_id,
        "worker": worker,
        "ttl": int(ttl),
    }


def reserve(
    repo: str,
    worker: str,
    claim_id: str,
    source: str,
    model: str,
    ttl: int,
    runtime_model: str = "",
) -> bool:
    """Atomically reserve one pair for this claim; False when another claim holds it."""
    if not core.enabled():
        raise RuntimeError("the factory store is required for model reservations")
    rows = core.store().batch(
        [reserve_statement(repo, worker, claim_id, source, model, ttl, runtime_model)]
    )[0]
    return bool(rows) and str(rows[0].get("claim_id") or "") == claim_id


def release_statement(claim_id: str) -> core.Statement:
    """Delete every model reservation owned by one claim."""
    return (
        "DELETE FROM factory_model_reservation WHERE claim_id = :claim",
        {"claim": claim_id},
    )


def renew_statement(claim_id: str, ttl: int) -> core.Statement:
    """Extend every model reservation owned by one claim."""
    return (
        "UPDATE factory_model_reservation SET expires_at = max(expires_at, unixepoch() + :ttl)"
        " WHERE claim_id = :claim",
        {"claim": claim_id, "ttl": int(ttl)},
    )


def active(repo: str) -> list[dict[str, Any]]:
    """Every unexpired reservation for one repository, oldest claim first."""
    if not core.enabled():
        return []
    return [
        dict(row)
        for row in core.store().read(
            "SELECT source, model, runtime_model, worker, claim_id, acquired_at, expires_at"
            " FROM factory_model_reservation"
            " WHERE repo = :repo AND expires_at > unixepoch()"
            " ORDER BY source, model, worker",
            {"repo": repo},
        )
    ]


def active_pairs(repo: str) -> set[tuple[str, str]]:
    """The active ``(source, model)`` pairs, including source-wide ``*`` rows."""
    return {(str(row["source"]), str(row["model"])) for row in active(repo)}


def for_claim(repo: str, claim_id: str) -> list[dict[str, Any]]:
    """This claim's active reservations in the order they were acquired."""
    if not core.enabled() or not claim_id:
        return []
    return [
        dict(row)
        for row in core.store().read(
            "SELECT source, model, runtime_model, worker, claim_id, acquired_at, expires_at"
            " FROM factory_model_reservation"
            " WHERE repo = :repo AND claim_id = :claim AND expires_at > unixepoch()"
            " ORDER BY acquired_at, source, model",
            {"repo": repo, "claim": claim_id},
        )
    ]


def prune(repo: str) -> int:
    """Delete reservations that have been expired for at least a day."""
    if not core.enabled():
        return 0
    rows = core.store().batch(
        [
            (
                "DELETE FROM factory_model_reservation"
                " WHERE repo = :repo AND expires_at <= unixepoch() - 86400"
                " RETURNING 1 AS x",
                {"repo": repo},
            )
        ]
    )[0]
    return len(rows)
