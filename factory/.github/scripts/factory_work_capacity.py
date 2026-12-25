"""Entry capacity and roster-mode decisions for the work controller (rotisserie #900). Controller passes its live namespace as ctx."""
from __future__ import annotations
from typing import Any

import factory_work_lease_reconcile


def entry_unit_cap(ctx) -> int:
    """Return the effective Entry cap: enabled OmniRoute's free pool, else
    the operator-configured ``FACTORY_ENTRY_CAP`` setting.
    """
    if ctx.omniroute_enabled():
        return ctx.env_positive_int('FACTORY_OMNIROUTE_FREE_ENTRY_CAP', ctx.DEFAULT_OMNIROUTE_FREE_ENTRY_CAP)
    return ctx.entry_cap()


def in_flight_entry_units(ctx) -> int:
    """Count Entry runs and equivalent leases occupying Entry capacity.

    Occupied units are workers with a queued/in-progress Fixed Model Factory
    Entry or an active fixed-model lease. Unresolved numeric run identities
    each consume one extra unit; an unprovable run listing fails closed at
    the effective Entry cap.
    """
    cap = ctx.entry_unit_cap()
    active_result = ctx.active_fixed_workers()
    workers, unresolved = (active_result[0], active_result[1])
    if any((not item.isdigit() for item in unresolved)):
        return cap
    leased: set[int] = set()
    for _, owner in ctx.owned_targets():
        match = ctx.FIXED_OWNER_RE.fullmatch(owner)
        if match:
            leased.add(int(match.group('worker')))
    return len(set(workers) | leased) + len(unresolved)


def entry_capacity(ctx) -> dict[str, int]:
    """Return the vendor-neutral Entry occupancy snapshot for dispatch.

    ``cap`` is OmniRoute's free pool while that source is enabled and
    ``FACTORY_ENTRY_CAP`` otherwise.
    """
    enabled = ctx.omniroute_enabled()
    in_flight = ctx.in_flight_entry_units()
    cap = ctx.entry_unit_cap()
    return {'enabled': int(enabled), 'in_flight': in_flight, 'cap': cap, 'remaining': ctx.remaining_entry_slots(in_flight, cap=cap, enabled=enabled)}


def entry_has_capacity(ctx) -> bool:
    """Return whether a new Entry session may start."""
    return ctx.entry_capacity()['remaining'] > 0


def signal_completion_mode(ctx, *, now_epoch: int | None=None) -> dict[str, object]:
    """Signal dispatcher completion mode without directly assigning or launching.

    The entry completion signal wakes dispatcher roster mode and does not
    directly assign or launch Factory entries. Demand-driven completion
    allocation runs inside the dispatcher serialization boundary.
    """
    now_epoch = int(ctx.time.time()) if now_epoch is None else now_epoch
    ctx.reconcile_stale_leases(now_epoch=now_epoch)
    issues = ctx.list_issues()
    prs = ctx.list_prs()
    from factory_work_policy import factory_review_backlog_count
    backlog = ctx.factory_review_backlog_count(prs)
    snapshot = ctx.entry_capacity()
    from factory_capacity_policy import completion_worker_target, FleetDemand
    demand = FleetDemand(completion=sum((1 for pr in prs if pr.get('state') == 'OPEN' and (not pr.get('isDraft')))), production=len(issues), idle_workers=0)
    target = completion_worker_target(demand)
    return {'signal': 'completion', 'backlog': backlog, 'completion_target': target, 'capacity': {'enabled': int(snapshot['enabled']), 'in_flight': snapshot['in_flight'], 'cap': snapshot['cap'], 'remaining': snapshot['remaining']}, 'assignments': []}


def signal_roster_mode(ctx, *, now_epoch: int | None=None) -> dict[str, object]:
    """Signal roster mode for broad bootstrap dispatch.

    Broad bootstrap signals roster mode that cannot create a
    self-perpetuating roster chain.
    """
    now_epoch = int(ctx.time.time()) if now_epoch is None else now_epoch
    ctx.reconcile_stale_leases(now_epoch=now_epoch)
    snapshot = ctx.entry_capacity()
    return {'signal': 'roster', 'capacity': {'enabled': int(snapshot['enabled']), 'in_flight': snapshot['in_flight'], 'cap': snapshot['cap'], 'remaining': snapshot['remaining']}, 'assignments': []}


def runtime_quota_block_reason(ctx, worker: str) -> str | None:
    """Pause a shared free account until quota reset after a trusted quota error."""
    sources = ctx.worker_sources()
    source = sources.get(worker)
    if source not in {'z-ai', 'kilo-auto', 'mistral', 'ollama-cloud'}:
        return None
    try:
        from factory_state_operations import enabled as store_enabled, filter_workers
        if store_enabled():
            allowed, blocked = filter_workers(ctx.REPO, [worker])
            return None if allowed else '; '.join(blocked)
    except Exception as exc:
        print(f'[factory-controller] store health unavailable: {type(exc).__name__}', file=ctx.sys.stderr)
    return f'Factory {worker} deferred: shared provider health unavailable'


def is_authorized_fixed_worker(ctx, worker: str) -> bool:
    """Accept canonical worker IDs only when the roster actually contains them.

    Owner-label parsers deliberately recognize any positive decimal ID to
    preserve existing lease state, but assignment is restricted to the roster.
    """
    return ctx.re.fullmatch('(?:[6-9]|[1-9][0-9]+)', worker) is not None and worker in ctx.worker_sources()


def worker_skip_reason(ctx, worker: str, *, operator_force: bool=False, named: bool=False) -> str | None:
    """Return why this worker itself cannot take work now, or None.

    These checks are about the worker (switch, pause, credentials, lease, budget,
    entry capacity), not the shared work pool: a reason is not evidence of no work.
    Operator force skips the factory's own pacing (quota pauses, cooldowns, daily
    budgets, entry caps), never missing credentials or a running worker. A turned-off
    provider (factory_fleet_switch) holds even under force unless the request
    ``named`` that provider.
    """
    if not operator_force:
        quota_pause = ctx.quota_pause_for(worker)
        if quota_pause is not None:
            return ctx.describe_quota_pause(quota_pause)
        runtime_pause = ctx.runtime_quota_block_reason(worker)
        if runtime_pause is not None:
            return runtime_pause
    try:
        sources = ctx.worker_sources()
        source = sources.get(str(worker), '')
        from factory_fleet_switch import provider_reason
        if not named and (switched_off := provider_reason(source)):
            return f'Factory {worker}: {switched_off}'
        from factory_dispatch_credential_filter import ANONYMOUS, TRUTHY, source_requirements
        needs = source_requirements(source)
        if source not in ANONYMOUS and needs is not None:
            env = dict(ctx.os.environ)
            if not all((env.get(key, '').lower() in TRUTHY for key in needs)):
                return f'Factory {worker} missing provider credentials'
        elif source and source not in ANONYMOUS and (needs is None):
            return f'Factory {worker} has unknown provider configuration'
    except Exception as exc:
        return f'credential eligibility unavailable for Factory {worker} ({type(exc).__name__})'
    if factory_work_lease_reconcile.worker_looks_busy(ctx, worker):
        return f'Factory {worker} already has an active lease'
    if operator_force:
        return None
    budget_reason = ctx.budget_block_reason(worker)
    if budget_reason is not None:
        return budget_reason
    snapshot = factory_work_lease_reconcile.shared_entry_capacity(ctx)
    if snapshot['remaining'] <= 0:
        return f'Entry capacity reached (in_flight={snapshot['in_flight']} cap={snapshot['cap']})'
    return None
