"""Workflow stage per item on the libSQL store, and the reads label projection needs (#742).

``record_stage`` is fenced: one statement writes only while the caller's claim
holds the target. ``backfill_inferred`` copies what labels already show, marked
``inferred``; it never replaces a recorded stage. Every function raises when the
store is not configured or not reachable, so callers fail closed.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import factory_libsql as libsql
import factory_turso_core as core
from factory_state_ledger_core import _target_key

STAGES = (
    "factory:ready",
    "factory:review",
    "factory:changes-requested",
    "factory:ci",
    "factory:building",
)
_UPSERT = (
    " ON CONFLICT (repo, number) DO UPDATE SET stage = excluded.stage,"
    " provenance = excluded.provenance, claim_id = excluded.claim_id,"
    " updated_at = excluded.updated_at"
)


def _db() -> core.Store:
    if not core.enabled():
        raise libsql.StoreUnavailable("factory store is not configured")
    return core.store()


def _check(number: int, stage: str | None) -> None:
    if type(number) is not int or number < 1 or (stage is not None and stage not in STAGES):
        raise ValueError(f"invalid stage record (number={number!r}, stage={stage!r})")


def record_stage(repo: str, number: int, stage: str | None, claim_id: str) -> bool:
    """Record ``stage`` (``None``: no stage) while ``claim_id`` holds ``number``."""
    _check(number, stage)
    (rows,) = _db().batch(
        [
            (
                "INSERT INTO factory_item_stage"
                " (repo, number, stage, provenance, claim_id, updated_at)"
                " SELECT :repo, :number, :stage, 'recorded', :claim, unixepoch()"
                " WHERE EXISTS (SELECT 1 FROM factory_lease WHERE lease_key = :key"
                " AND claim_id = :claim AND expires_at > unixepoch())"
                f"{_UPSERT} RETURNING 1 AS x",
                {
                    "repo": repo,
                    "number": number,
                    "stage": stage,
                    "claim": claim_id,
                    "key": _target_key(repo, number),
                },
            )
        ]
    )
    return bool(rows)


def demote_ready(repo: str, stages: Mapping[int, str]) -> list[int]:
    """Move ready items to a repair stage when their current head says they are not ready.

    Existing ready rows change even without a claim. A row already in another
    stage keeps it; an item with no row gets a recorded row for the new stage.
    """
    for number, stage in stages.items():
        _check(number, stage)
        if stage not in ("factory:ci", "factory:changes-requested"):
            raise ValueError(f"invalid ready demotion stage {stage!r}")
    if not stages:
        return []
    results = _db().batch(
        [
            (
                "INSERT INTO factory_item_stage"
                " (repo, number, stage, provenance, claim_id, updated_at)"
                " VALUES (:repo, :number, :stage, 'recorded', NULL, unixepoch())"
                " ON CONFLICT (repo, number) DO UPDATE SET stage = excluded.stage,"
                " provenance = 'recorded', claim_id = NULL, updated_at = excluded.updated_at"
                " WHERE factory_item_stage.stage = 'factory:ready' RETURNING number",
                {"repo": repo, "number": number, "stage": stage},
            )
            for number, stage in sorted(stages.items())
        ]
    )
    return [int(rows[0]["number"]) for rows in results if rows]


def backfill_inferred(repo: str, stages: Mapping[int, str | None]) -> list[int]:
    """Copy label stages in one batch; returns the numbers written or refreshed."""
    for number, stage in stages.items():
        _check(number, stage)
    if not stages:
        return []
    results = _db().batch(
        [
            (
                "INSERT INTO factory_item_stage"
                " (repo, number, stage, provenance, claim_id, updated_at)"
                " VALUES (:repo, :number, :stage, 'inferred', NULL, unixepoch())"
                f"{_UPSERT} WHERE factory_item_stage.provenance = 'inferred'"
                " AND factory_item_stage.stage IS NOT excluded.stage RETURNING number",
                {"repo": repo, "number": number, "stage": stage},
            )
            for number, stage in sorted(stages.items())
        ]
    )
    return [int(rows[0]["number"]) for rows in results if rows]


def read_projection_facts(
    repo: str,
) -> tuple[dict[int, list[dict[str, Any]]], dict[int, tuple[str | None, str]]]:
    """Held rows per item (expired ones too, marked) and each item's stage record."""
    leases, stages = _db().reads(
        [
            (
                "SELECT number, kind, worker, operation, external, claim_id,"
                " detail ->> 'client' AS client, expires_at > unixepoch() AS active,"
                " acquired_at, expires_at"
                " FROM factory_lease WHERE repo = :repo AND kind IN ('target', 'slot')"
                " AND number IS NOT NULL",
                {"repo": repo},
            ),
            (
                "SELECT number, stage, provenance FROM factory_item_stage WHERE repo = :repo",
                {"repo": repo},
            ),
        ]
    )
    held: dict[int, list[dict[str, Any]]] = {}
    for row in leases:
        held.setdefault(int(row["number"]), []).append(dict(row))
    return held, {int(row["number"]): (row["stage"], str(row["provenance"])) for row in stages}
