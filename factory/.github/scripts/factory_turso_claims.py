"""The one admission decision, and the single serialized section in the factory.

Every admission decision is re-read and re-validated inside these statements
against current store rows, so callers may overlap their snapshot, reconcile,
ranking and dispatch phases freely: nothing here trusts a caller's view. One
guarded statement refuses a held worker or target, a spent per-source
concurrency or daily budget, a spent daily source cap, an external WIP count
that grew mid-pass, a taken slot or slot provider collision, a full entry cap
and a taken urgent reserve, and writes the anchor row only when all hold.
"""

from __future__ import annotations

import os
from typing import Any

import factory_turso_core as core
from factory_state_ledger_core import _keys, _target_key

ORIGIN = "github-actions"
DAILY_CAP_GUARD = (
    "(:cap IS NULL OR (SELECT count(*) FROM factory_state_events WHERE repo = :repo"
    " AND event_type = 'worker_assigned' AND source = :source"
    " AND created_at >= unixepoch('now', 'start of day')) < :cap)"
)
def concurrency_default(source: str) -> int:
    """Checked-in per-source concurrency used when no operator budget row exists.

    ``claim_statements`` binds this as ``:concurrency_default`` so the atomic
    guard enforces the checked-in default (Meta: 8) in the same CAS as an
    operator ``factory_provider_budget.concurrency_limit`` row, which still
    overrides it in either direction via the coalesce below.
    """
    try:
        from factory_source_budget import SOURCE_CONCURRENCY_DEFAULTS

        return int(SOURCE_CONCURRENCY_DEFAULTS.get(source, 1_000_000_000))
    except Exception:  # noqa: BLE001 - staged copies may carry only this module
        return 1_000_000_000


BUDGET_GUARD = (
    "(SELECT count(*) FROM factory_provider_reservation WHERE repo = :repo"
    " AND source = :source AND expires_at > unixepoch()) < coalesce((SELECT concurrency_limit"
    " FROM factory_provider_budget WHERE repo = :repo AND source = :source), :concurrency_default)"
    " AND (SELECT count(*) FROM factory_state_events WHERE repo = :repo"
    " AND event_type = 'worker_assigned' AND source = :source"
    " AND created_at >= unixepoch('now', 'start of day')) < coalesce((SELECT daily_limit"
    " FROM factory_provider_budget WHERE repo = :repo AND source = :source), 1000000000)"
)
EXTERNAL_WIP = (
    "(SELECT count(*) FROM factory_lease WHERE repo = :repo AND kind = 'external' AND wip = 1)"
)
ENTRY_CAP_GUARD = (
    "(:entry_cap IS NULL OR (SELECT count(*) FROM factory_lease WHERE repo = :repo"
    " AND kind = 'worker' AND expires_at > unixepoch()) < :entry_cap)"
)


def daily_cap(worker: str, source: str) -> int | None:
    from factory_source_budget import PROTECTED_WORKERS, load_budgets

    return None if int(worker) in PROTECTED_WORKERS else load_budgets().get(source)


def claim_statements(
    repo: str,
    worker: str,
    numbers: list[int],
    ttl: int,
    token: str,
    source: str,
    *,
    external_wip_seen: int | None,
    cap: int | None,
    slot: tuple[str, int, bool] | None = None,
    urgent_reserve_targets: tuple[int, ...] = (), run_id: str = "",
    entry_cap: int | None = None,
) -> list[core.Statement]:
    """The acquisition batch: anchor worker row, then targets, reservation and event.

    ``run_id`` lands on the worker row when known; dispatcher paths claim
    before dispatching, so they use :func:`bind_claim_run` afterwards instead.
    """
    if run_id and not run_id.isdecimal():
        raise ValueError("invalid entry run ID")
    worker_key = _keys(repo, worker, [])[0]
    targets = sorted(set(numbers))
    if slot is None:
        held = _keys(repo, worker, targets)
        extra_keys: list[tuple[str, int]] = [(_target_key(repo, n), n) for n in targets]
        slot_sql, slot_params = core.free_slot_targets_guard(targets)
    else:
        from factory_state_ledger_slots import slot_key

        name, number, distinct = slot
        held = [worker_key, _target_key(repo, number), slot_key(repo, number, name)]
        extra_keys = [(slot_key(repo, number, name), number)]
        slot_sql = (
            "(:distinct = 0 OR NOT EXISTS (SELECT 1 FROM factory_lease WHERE repo = :repo"
            " AND kind = 'slot' AND number = :slot_number AND source = :source"
            " AND expires_at > unixepoch()))"
        )
        slot_params = {"distinct": int(distinct), "slot_number": number}
    from factory_split_identity import guard as split_guard

    split_sql, split_params = split_guard(targets[0] if len(targets) == 1 else None)
    free_sql, free_params = core.free_keys_guard(held)
    urgent_sql, urgent_params = core.urgent_reserve_guard(repo, urgent_reserve_targets, targets)
    guard = (
        f"{free_sql} AND {DAILY_CAP_GUARD} AND {BUDGET_GUARD} AND {slot_sql} AND {split_sql}"
        f" AND (:wip_seen IS NULL OR {EXTERNAL_WIP} <= :wip_seen)"
        f" AND {ENTRY_CAP_GUARD} AND {urgent_sql}",
        {
            **free_params,
            **slot_params,
            **split_params,
            "cap": cap,
            "entry_cap": entry_cap,
            "concurrency_default": concurrency_default(source),
            "source": source,
            "wip_seen": external_wip_seen,
            **urgent_params,
        },
    )
    operation = None if slot is None else f"slot:{slot[0]}"
    common = {
        "repo": repo,
        "token": token,
        "ttl": ttl,
        "worker": worker,
        "source": source,
        "targets": targets,
        "operation": operation,
        "slot": None if slot is None else slot[0],
    }
    worker_detail = {**({"urgent_reserve": True} if urgent_reserve_targets else {}),
                     **({"run_id": run_id} if run_id else {})}
    statements = [core.lease_upsert(
        key=worker_key, kind="worker", guard=guard, detail=worker_detail, **common,
    )]
    mine = core.held_guard(worker_key, token)
    for key, number in extra_keys:
        kind = "target" if slot is None else "slot"
        statements.append(
            core.lease_upsert(key=key, kind=kind, guard=mine, number=number, **common)
        )
    statements.append(
        (
            "INSERT INTO factory_provider_reservation (claim_id, repo, worker, source, expires_at)"
            " SELECT :token, :repo, :worker, :source, unixepoch() + :ttl"
            f" WHERE {mine[0]}",
            {
                **mine[1],
                "token": token,
                "repo": repo,
                "worker": worker,
                "source": source,
                "ttl": ttl,
            },
        )
    )
    detail: dict[str, Any] = {
        "event_id": f"assigned:{token}",
        "claim_id": token,
        "worker": worker,
        "targets": targets,
        "run_id": os.environ.get("GITHUB_RUN_ID", ""),
        "source": source,
    }
    if slot is not None:
        detail["slot"] = slot[0]
    statements.append(
        core.event_insert(
            repo,
            ORIGIN,
            "worker_assigned",
            detail,
            subject_type="worker",
            subject_number=int(worker),
            guard=mine,
        )
    )
    return statements
