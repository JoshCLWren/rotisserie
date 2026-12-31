"""Worker claims, controller operation leases and lease listing on the libSQL store.

The same public functions as the retired Neon ledger (``factory_state_ledger``), so the
cutover changes the facade's imports, not its callers. The repository advisory
lock is gone: each acquisition is one batch whose anchor row is written only
when every key is free, the external work-in-progress count still matches, the
provider's daily cap and budget have room and the entry cap has a free unit,
all checked inside that one statement against current store rows. Callers may
compute eligibility from snapshots freely; no admission decision trusts those
snapshots, because the batch re-reads every count it guards on.
"""

from __future__ import annotations

import os
import uuid
from typing import Any

import factory_turso_core as core
from factory_state_ledger_core import LEASE_PREFIX, WORKER_RE, _keys, _target_key
from factory_state_ledger_operations import OPERATION_LEASE_TTL_SECONDS, _operation_request
from factory_turso_claims import ORIGIN, claim_statements, daily_cap  # noqa: F401  re-exported
from factory_turso_model_reservations import release_statement as release_model_statement
from factory_work_policy import FIXED_LEASE_TTL_SECONDS


def _unconfigured(message: str) -> None:
    if core.required():
        raise RuntimeError(message)


def acquire_lease(
    repo: str,
    worker: str,
    numbers: list[int],
    ttl: int = FIXED_LEASE_TTL_SECONDS,
    *,
    external_wip_seen: int | None = None,
    explicit: bool = False,
    urgent_reserve_targets: tuple[int, ...] = (), run_id: str = "",
) -> str | None:
    """Claim UUID on success, ``None`` on conflict or ineligibility, ``''`` without a store.

    The factory's own picks raise ``ClaimsPaused`` while store usage is
    critical. Store faults precede that pause: an unreachable or BLOCKED
    store surfaces as ``StoreUnavailable``/``StoreBlocked`` (a loud failure),
    never silenced into a graceful pause skip, while a paused claim on a
    reachable store still grants nothing. An operator's explicit target
    (``explicit``) is never paused by usage; an exhausted store still
    refuses it.
    """
    if (not WORKER_RE.fullmatch(worker) or not numbers or any(n <= 0 for n in numbers)
            or (run_id and not run_id.isdecimal())):
        raise ValueError("invalid factory lease target or worker")
    if not 60 <= ttl <= 86400:
        raise ValueError("invalid factory lease TTL")
    if not core.enabled():
        _unconfigured("trusted factory dispatcher requires the factory store")
        return ""
    # Touch the store before the usage pause so its faults win precedence
    # (see the docstring); the pause below still writes nothing.
    db = core.store()
    if not explicit:
        core.refuse_if_paused()
    from factory_capacity_policy import entry_unit_cap
    from factory_turso_operations import eligible_source

    source = eligible_source(db, repo, worker, explicit=explicit)
    if source is None:
        return None
    token = str(uuid.uuid4())
    statements = claim_statements(
        repo,
        worker,
        numbers,
        ttl,
        token,
        source,
        external_wip_seen=external_wip_seen,
        cap=daily_cap(worker, source),
        urgent_reserve_targets=urgent_reserve_targets,
        run_id=run_id,
        # Capacity admission re-validates inside the batch against current
        # store rows; the controller's entry snapshot is only a prefilter.
        # Explicit operator claims keep their verbatim bypass (as with the
        # usage pause above), so forced and urgent operator paths are unchanged.
        entry_cap=None if explicit else entry_unit_cap(),
    )
    worker_key = _keys(repo, worker, [])[0]
    core.reconciled_batch(db, statements, lambda: core.claim_of(db, worker_key) == token)
    return token if core.claim_of(db, worker_key) == token else None


def release_lease(repo: str, worker: str, token: str, reason: str) -> bool:
    """Release every row and the reservation of exactly this claim; a newer claim is untouched."""
    if not core.enabled() or not token:
        return False
    db = core.store()
    worker_key = _keys(repo, worker, [])[0]
    event_id = f"released:{token}"
    statements = [
        (
            "INSERT OR IGNORE INTO factory_state_events (repo, origin, event_type, subject_type,"
            " subject_number, event_id, worker, claim_id, created_at, detail)"
            " SELECT :repo, :origin, 'worker_released', 'worker', :number, :event_id, :worker,"
            " :token, unixepoch(), json_object('claim_id', :token, 'worker', :worker,"
            " 'reason', :reason, 'targets', json(targets), 'repo', :repo, 'event_id', :event_id)"
            " FROM factory_lease WHERE lease_key = :key AND claim_id = :token RETURNING id",
            {
                "repo": repo,
                "origin": ORIGIN,
                "number": int(worker),
                "event_id": event_id,
                "worker": worker,
                "token": token,
                "reason": reason,
                "key": worker_key,
            },
        ),
        (
            "DELETE FROM factory_lease WHERE repo = :repo AND claim_id = :token"
            " AND kind IN ('worker', 'target', 'slot')",
            {"repo": repo, "token": token},
        ),
        (
            "DELETE FROM factory_provider_reservation WHERE claim_id = :token",
            {"token": token},
        ),
        release_model_statement(token),
    ]
    result = core.reconciled_batch(db, statements, lambda: core.event_exists(db, event_id))
    return bool(result[0]) if result is not None else True


def confirmed_review_release(repo: str, worker: str, token: str, number: int, receipt: object) -> bool:
    """Only the original worker's transactional release event can prove a review handoff."""
    if not token or type(number) is not int or number <= 0 or not isinstance(receipt, dict):
        return False
    if receipt.get("ownership_verified") is False:
        return False
    if receipt.get("status") == "released":
        if (receipt.get("claim_id") != token or receipt.get("claim_released") is not True
                or any(receipt.get(key) != [] for key in ("failed", "deferred", "labels_pending"))
                or not all(isinstance(receipt.get(k), list) for k in ("released", "already_released"))
                or number not in receipt["released"] + receipt["already_released"]):
            return False
    elif receipt != {"status": "stale_completion", "released": []}:
        # Includes successful-process quota deferrals and unknown controller responses.
        return False
    if not core.enabled():
        return False
    # A model-side release can precede cleanup. A stale/no-claim response alone
    # proves nothing: require the exact transactional event AND no successor lease.
    return bool(core.store().read(
        "SELECT 1 FROM factory_state_events AS e WHERE e.repo = :repo AND e.origin = :origin"
        " AND e.event_type = 'worker_released' AND e.worker = :worker AND e.claim_id = :claim"
        " AND e.event_id = :event AND EXISTS (SELECT 1 FROM json_each(e.detail, '$.targets')"
        " WHERE type = 'integer' AND value = :number)"
        " AND NOT EXISTS (SELECT 1 FROM factory_lease WHERE lease_key IN (:wk, :target)) LIMIT 1",
        {"repo": repo, "origin": ORIGIN, "worker": worker, "claim": token,
         "event": f"released:{token}", "number": number, "wk": _keys(repo, worker, [])[0],
         "target": _target_key(repo, number)},
    ))


def worker_claim(
    repo: str, worker: str, *, active_only: bool = False
) -> tuple[str, list[int]] | None:
    if not core.enabled():
        return None
    import json

    rows = core.store().read(
        "SELECT claim_id, targets FROM factory_lease WHERE lease_key = :k"
        " AND (:any = 1 OR expires_at > unixepoch())",
        {"k": _keys(repo, worker, [])[0], "any": int(not active_only)},
    )
    if not rows:
        return None
    return str(rows[0]["claim_id"]), [int(n) for n in json.loads(rows[0]["targets"])]


def release_worker(repo: str, worker: str, reason: str) -> bool:
    claim = worker_claim(repo, worker)
    return release_lease(repo, worker, claim[0], reason) if claim else False


def renewal_statements(repo: str, workers: list[str], ttl: int) -> list[core.Statement]:
    """Two statements for any number of verified workers: reservations, then lease rows."""
    import json

    keys = json.dumps([_keys(repo, worker, [])[0] for worker in sorted(set(workers))])
    claims = (
        "(SELECT claim_id FROM factory_lease WHERE lease_key IN"
        " (SELECT value FROM json_each(:keys)) AND expires_at > unixepoch())"
    )
    return _extend(claims, {"keys": keys, "ttl": ttl, "repo": repo})


def claim_renewal_statements(repo: str, claim_ids: list[str], ttl: int) -> list[core.Statement]:
    """Renew exactly these claims, never whichever claim a worker ID holds now."""
    import json

    claims = (
        "(SELECT claim_id FROM factory_lease WHERE kind = 'worker' AND expires_at > unixepoch()"
        " AND claim_id IN (SELECT value FROM json_each(:claims)))"
    )
    return _extend(claims, {"claims": json.dumps(sorted(set(claim_ids))), "ttl": ttl, "repo": repo})


def bind_run_statements(repo: str, claim_id: str, run_id: str, ttl: int) -> list[core.Statement]:
    """Record the Entry run that executes this claim on its worker row, then renew the claim."""
    bind = (
        "UPDATE factory_lease SET detail = json_set(coalesce(detail, '{}'), '$.run_id', :run)"
        " WHERE repo = :repo AND claim_id = :claim AND kind = 'worker'"
        " AND expires_at > unixepoch()",
        {"repo": repo, "claim": claim_id, "run": run_id},
    )
    return [bind, *claim_renewal_statements(repo, [claim_id], ttl)]


def bind_claim_run(repo: str, claim_id: str, run_id: str, ttl: int = FIXED_LEASE_TTL_SECONDS) -> bool:
    """Record the dispatched Entry run on a live claim and renew it; False when unbound."""
    if not core.enabled() or not claim_id or not run_id.isdecimal():
        return False
    results = core.store().batch(bind_run_statements(repo, claim_id, run_id, ttl))
    return any(row["kind"] == "worker" for row in results[-1])


def _extend(claims: str, params: dict[str, Any]) -> list[core.Statement]:
    return [
        (
            "UPDATE factory_provider_reservation"
            " SET expires_at = max(expires_at, unixepoch() + :ttl)"
            f" WHERE claim_id IN {claims}",
            params,
        ),
        (
            "UPDATE factory_model_reservation SET expires_at = max(expires_at, unixepoch() + :ttl)"
            f" WHERE claim_id IN {claims}",
            params,
        ),
        (
            "UPDATE factory_lease SET expires_at = max(expires_at, unixepoch() + :ttl)"
            f" WHERE claim_id IN {claims} AND repo = :repo AND expires_at > unixepoch()"
            " AND kind IN ('worker', 'target', 'slot') RETURNING kind",
            params,
        ),
    ]


def renew_verified_workers(repo: str, workers: list[str]) -> int:
    """Renew workers the trusted controller verified alive; returns claims extended."""
    if not core.enabled() or not workers:
        return 0
    if any(not WORKER_RE.fullmatch(worker) for worker in workers):
        raise ValueError("invalid verified worker ID")
    _, _, leases = core.store().batch(renewal_statements(repo, workers, FIXED_LEASE_TTL_SECONDS))
    return sum(1 for row in leases if row["kind"] == "worker")


def renew_owned_claims(repo: str, claim_ids: list[str]) -> int:
    """Renew claims whose own recorded Entry run is still executing."""
    if not core.enabled() or not claim_ids:
        return 0
    statements = claim_renewal_statements(repo, claim_ids, FIXED_LEASE_TTL_SECONDS)
    _, _, leases = core.store().batch(statements)
    return sum(1 for row in leases if row["kind"] == "worker")


def acquire_operation_lease(
    repo: str, holder: str, number: int, ttl: int = OPERATION_LEASE_TTL_SECONDS
) -> str | None:
    """Hold one target for a short controller operation; no provider capacity is reserved."""
    _operation_request(holder, number, ttl)
    if not core.enabled():
        _unconfigured("trusted factory controller requires the factory store")
        return ""
    db = core.store()
    token = str(uuid.uuid4())
    key = _target_key(repo, number)
    key_sql, key_params = core.free_keys_guard([key])
    slot_sql, slot_params = core.free_slot_targets_guard([number])
    statements = [
        core.lease_upsert(
            key=key,
            repo=repo,
            kind="target",
            token=token,
            ttl=ttl,
            number=number,
            operation=holder,
            targets=[number],
            guard=(f"{key_sql} AND {slot_sql}", {**key_params, **slot_params}),
        ),
        core.event_insert(
            repo,
            ORIGIN,
            "operation_lease_acquired",
            {
                "event_id": f"operation:{token}",
                "claim_id": token,
                "operation": holder,
                "run_id": os.environ.get("GITHUB_RUN_ID", ""),
            },
            subject_type="target",
            subject_number=number,
            guard=core.held_guard(key, token),
        ),
    ]
    core.reconciled_batch(db, statements, lambda: core.claim_of(db, key) == token)
    return token if core.claim_of(db, key) == token else None


def release_operation_lease(repo: str, number: int, token: str, reason: str) -> bool:
    """Release only this operation claim; a worker claim on the target is untouchable."""
    if not core.enabled() or not token:
        return False
    db = core.store()
    key = _target_key(repo, number)
    event_id = f"operation-released:{token}"
    guard = (
        "EXISTS (SELECT 1 FROM factory_lease WHERE lease_key = :g_key AND claim_id = :g_token"
        " AND operation IS NOT NULL AND worker IS NULL AND external = 0)",
        {"g_key": key, "g_token": token},
    )
    statements = [
        core.event_insert(
            repo,
            ORIGIN,
            "operation_lease_released",
            {"event_id": event_id, "claim_id": token, "reason": reason},
            subject_type="target",
            subject_number=number,
            guard=guard,
        ),
        (
            "DELETE FROM factory_lease WHERE lease_key = :key AND claim_id = :token"
            " AND worker IS NULL AND external = 0",
            {"key": key, "token": token},
        ),
    ]
    result = core.reconciled_batch(db, statements, lambda: core.event_exists(db, event_id))
    return bool(result[0]) if result is not None else True


def target_lease(repo: str, number: int) -> dict[str, Any] | None:
    if not core.enabled():
        raise RuntimeError("factory store is not configured")
    rows = core.store().read(
        "SELECT *, 1 AS active, expires_at - unixepoch() AS remaining_seconds"
        " FROM factory_lease WHERE lease_key = :k AND expires_at > unixepoch()",
        {"k": _target_key(repo, number)},
    )
    if not rows:
        return None
    return {**core.lease_row(rows[0]), "remaining_seconds": int(rows[0]["remaining_seconds"])}


def list_leases(repo: str) -> list[dict[str, Any]]:
    if not core.enabled():
        raise RuntimeError("factory store is not configured")
    rows = core.store().read(
        f"SELECT *, {core.LIVE} AS active FROM factory_lease WHERE repo = :repo"
        " ORDER BY lease_key",
        {"repo": repo},
    )
    return [core.lease_row(row) for row in rows if str(row["lease_key"]).startswith(LEASE_PREFIX)]


def leased_issue_numbers(repo: str) -> set[int]:
    """Issue numbers under an active lease row for ``repo`` (the store lease source).

    Worker and target lease rows both carry their issue numbers in
    ``targets``; expired rows (``active`` false) do not protect a
    dependent. Returns an empty set only when the store is not enabled;
    a failed lease read propagates so callers fail closed instead of
    acting on an unknown lease set.
    """
    if not core.enabled():
        return set()
    numbers: set[int] = set()
    for lease in list_leases(repo):
        if not lease.get("active"):
            continue
        for target in lease.get("targets") or []:
            numbers.add(int(target))
    return numbers


def release_expired_leases(repo: str) -> int:
    """Delete factory rows expired over an hour ago; external claims are never purged."""
    if not core.enabled():
        raise RuntimeError("factory store is not configured")
    (rows,) = core.store().batch(
        [
            (
                "DELETE FROM factory_lease WHERE repo = :repo AND external = 0"
                " AND expires_at <= unixepoch() - 3600 RETURNING 1 AS x",
                {"repo": repo},
            )
        ]
    )
    return len(rows)


def forced_refusal(repo: str, worker: str, numbers: list[int]) -> None:
    """Explain why an operator's explicit claim was refused; raises RuntimeError."""
    from factory_turso_operations import eligibility

    db = core.store()
    keys = [_target_key(repo, n) for n in sorted(set(numbers))]
    held = db.read(
        "SELECT l.number, l.worker, l.claim_id, e.detail ->> 'run_id' AS run_id"
        " FROM factory_lease l LEFT JOIN factory_state_events e"
        " ON e.event_id = 'assigned:' || l.claim_id"
        f" WHERE l.lease_key IN ({', '.join(f':k{i}' for i in range(len(keys)))})"
        " AND l.expires_at > unixepoch() AND l.worker != :worker",
        {**{f"k{i}": key for i, key in enumerate(keys)}, "worker": worker},
    )
    if held:
        row = held[0]
        run = f", run {row['run_id']}" if row["run_id"] else ""
        raise RuntimeError(
            f"busy: #{row['number']} is held by worker {row['worker']}"
            f" (claim {str(row['claim_id'])[:8]}{run})"
        )
    _, rejected = eligibility(db, repo, [worker])
    if rejected:
        raise RuntimeError(f"Refused by provider capacity: {rejected[0]}")
    raise RuntimeError("Refused by provider capacity: the daily cap or concurrency budget is full")
