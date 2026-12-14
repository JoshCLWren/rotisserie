"""Active provider/model pair reservations on the durable factory store.

Trusted preparation reserves pairs before a model job starts. The model job
never writes this table: it receives the ordered reserved pairs as a job output
and may run only those. A ``model`` of ``*`` is a source-wide reservation used
when the trusted job has no usable catalog for that source; it serializes the
whole source and therefore also satisfies the pair invariant.

``FACTORY_MODEL_CONCURRENCY`` (default 2) lets one exact pair serve several
concurrent claims when that model has spare capacity. Slot 0 keeps the legacy
three-part key so reservations written before the change still exclude a pair;
higher slots use a four-part key. A source-wide reservation always stays at one.
The single Meta pair instead uses the Meta lane's effective concurrency.
"""

from __future__ import annotations

import json
from typing import Any

import factory_turso_core as core

SOURCE_WIDE = "*"


def model_concurrency() -> int:
    """How many claims may hold one exact pair at once (source-wide stays 1)."""
    try:
        import factory_settings

        return max(1, int(factory_settings.integer("FACTORY_MODEL_CONCURRENCY", 2)))
    except Exception:
        return 2


def pair_capacity(repo: str, source: str, model: str) -> int:
    """Concurrent claims one exact pair may serve.

    The Meta lane has exactly one pair, so its pair capacity is the source's
    effective concurrency (operator budget row, else the checked-in default),
    never below the global per-pair setting. The claim batch's BUDGET_GUARD
    remains the authoritative cap; this only stops preparation from
    stranding Meta claims the guard already admitted.
    """
    if model == SOURCE_WIDE:
        return 1
    try:
        from factory_provider_registry import META_SOURCE
    except Exception:  # noqa: BLE001 - staged copies may carry only this module
        return model_concurrency()
    if source != META_SOURCE:
        return model_concurrency()
    effective = model_concurrency()
    try:
        from factory_source_budget import SOURCE_CONCURRENCY_DEFAULTS

        effective = max(effective, int(SOURCE_CONCURRENCY_DEFAULTS.get(source, effective)))
    except Exception:  # noqa: BLE001
        pass
    if core.enabled():
        try:
            rows = core.store().read(
                "SELECT concurrency_limit FROM factory_provider_budget"
                " WHERE repo = :repo AND source = :source",
                {"repo": repo, "source": source},
            )
            limit = rows[0]["concurrency_limit"] if rows else None
            if limit is not None:
                effective = max(effective, int(limit))
        except Exception:  # noqa: BLE001 - claim guard still caps; prep falls back
            pass
    return effective


def reservation_key(repo: str, source: str, model: str, slot: int = 0) -> str:
    """Stable primary key for one repository/source/model slot.

    Slot 0 keeps the historical three-part key so a reservation written before
    concurrent slots existed still blocks the pair.
    """
    parts: list[object] = [repo, source, model]
    if slot:
        parts.append(slot)
    return json.dumps(parts, separators=(",", ":"), ensure_ascii=True)


def reserve_statement(
    repo: str,
    worker: str,
    claim_id: str,
    source: str,
    model: str,
    ttl: int,
    runtime_model: str = "",
    slot: int = 0,
    *,
    capacity: int | None = None,
) -> core.Statement:
    """Insert one active pair, or replace only an expired row with the same key.

    A source-wide row excludes every exact pair at the source, and an active
    source-wide row excludes any new exact pair. Exact pairs at one source do
    not exclude each other, which is the point of per-model reservations.
    """
    key = reservation_key(repo, source, model, slot)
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
        "                        AND expires_at > unixepoch())"
        "        AND (SELECT count(*) FROM factory_model_reservation"
        "             WHERE repo = :repo AND source = :source"
        "             AND model = :model AND expires_at > unixepoch()) < :capacity"
        "        AND NOT EXISTS (SELECT 1 FROM factory_model_reservation"
        "                        WHERE repo = :repo AND source = :source AND model = :model"
        "                        AND claim_id = :claim AND expires_at > unixepoch()))"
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
        "capacity": pair_capacity(repo, source, model) if capacity is None else capacity,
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
    """Atomically reserve one pair slot for this claim; False when all slots are held."""
    if not core.enabled():
        raise RuntimeError("the factory store is required for model reservations")
    slots = pair_capacity(repo, source, model)
    for slot in range(slots):
        rows = core.store().batch(
            [reserve_statement(
                repo, worker, claim_id, source, model, ttl, runtime_model, slot, capacity=slots
            )]
        )[0]
        if bool(rows) and str(rows[0].get("claim_id") or "") == claim_id:
            return True
    return False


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
            # rowid breaks same-second ties in insertion order; a source/model
            # tiebreak would flip primary/fallback on a retried preparation.
            " ORDER BY acquired_at, rowid",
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
