"""Demand-driven capacity allocation for factory workers."""
from __future__ import annotations

import math
import os
from collections.abc import Mapping
from dataclasses import dataclass

from factory_settings import integer as setting_integer

# OmniRoute's shared free coding pool 429s when many Entry smokes overlap.
# Three concurrent Entry/lease units is the working ceiling that still lets
# light-load Sessions start; dispatcher, assignment, and drain must share it.
# This cap applies only while the OmniRoute source is explicitly enabled.
DEFAULT_OMNIROUTE_FREE_ENTRY_CAP = 3
# Vendor-neutral Entry capacity for every other source. Operators change it
# through FACTORY_ENTRY_CAP; the default keeps prior multi-provider behavior.
DEFAULT_ENTRY_CAP = 12


def omniroute_enabled(raw: str | None = None) -> bool:
    """Return whether OmniRoute (including auto/*) may execute.

    Defaults to disabled for the 2026-09-06 incident. When false, every
    non-OmniRoute source shares ``FACTORY_ENTRY_CAP``. Explicit on/true/1
    re-enables OmniRoute; missing/empty/off/false/0 keep it dark.
    """
    value = (raw if raw is not None else os.environ.get("FACTORY_OMNIROUTE_ENABLED", "off"))
    return value.strip().lower() in {"1", "on", "true", "yes"}


def entry_cap(env: Mapping[str, str] | None = None) -> int:
    """Return the operator-configured, vendor-neutral Entry concurrency cap.

    The value comes from ``FACTORY_ENTRY_CAP`` in process environment, then
    the adopter repository variable, then ``DEFAULT_ENTRY_CAP``. It is the
    single gate shared by dispatch and assignment whenever
    OmniRoute is not explicitly enabled.
    """
    return setting_integer("FACTORY_ENTRY_CAP", DEFAULT_ENTRY_CAP, env)


def entry_unit_cap() -> int:
    """The effective cap the store claim batch guards on: the OmniRoute
    free-pool cap while OmniRoute is enabled, else ``FACTORY_ENTRY_CAP``.
    Mirrors the controller's entry snapshot so admission re-validates in the
    claim batch against the same number the snapshot prefiltered with."""
    if omniroute_enabled():
        return setting_integer(
            "FACTORY_OMNIROUTE_FREE_ENTRY_CAP", DEFAULT_OMNIROUTE_FREE_ENTRY_CAP
        )
    return entry_cap()




@dataclass(frozen=True)
class FleetDemand:
    """Current executable work and idle worker capacity."""

    completion: int
    production: int
    idle_workers: int

    def __post_init__(self) -> None:
        if self.completion < 0 or self.production < 0 or self.idle_workers < 0:
            raise ValueError("factory demand counts cannot be negative")

    @property
    def total(self) -> int:
        return self.completion + self.production

    @property
    def completion_share(self) -> float:
        """Return the fraction of executable demand that is completion work."""
        if self.total == 0:
            return 0.0
        return self.completion / self.total


def remaining_entry_slots(
    in_flight: int,
    *,
    cap: int | None = None,
    enabled: bool | None = None,
) -> int:
    """Return how many new Entry sessions may start.

    Args:
        in_flight: Occupied Entry runs plus equivalent fixed-model leases.
        cap: Maximum concurrent Entry units. When omitted, the OmniRoute free
            pool cap applies while that source is enabled and ``FACTORY_ENTRY_CAP``
            applies otherwise.
        enabled: Optional override for the OmniRoute enable gate. When omitted,
            reads ``FACTORY_OMNIROUTE_ENABLED`` (default off).

    Returns:
        Non-negative remaining slots under the effective capacity policy.

    Raises:
        ValueError: If ``in_flight`` or ``cap`` is negative.
    """
    if enabled is None:
        enabled = omniroute_enabled()
    if in_flight < 0:
        raise ValueError("in-flight factory entry count cannot be negative")
    if cap is None:
        cap = DEFAULT_OMNIROUTE_FREE_ENTRY_CAP if enabled else entry_cap()
    if cap < 0:
        raise ValueError("entry cap cannot be negative")
    return max(0, cap - in_flight)


def apply_entry_cap(
    demand: FleetDemand,
    in_flight: int,
    *,
    cap: int | None = None,
) -> FleetDemand:
    """Bound idle workers to remaining Entry slots.

    Args:
        demand: Uncapped completion/production demand and idle fleet size.
        in_flight: Occupied Entry runs plus equivalent fixed-model leases.
        cap: Maximum concurrent Entry units. When omitted, the effective
            capacity policy selects the OmniRoute free-pool cap or
            ``FACTORY_ENTRY_CAP``.

    Returns:
        The original demand when idle workers already fit the remaining
        slots; otherwise a copy whose idle count equals remaining slots.
    """
    remaining = remaining_entry_slots(in_flight, cap=cap)
    if remaining >= demand.idle_workers:
        return demand
    return FleetDemand(
        completion=demand.completion,
        production=demand.production,
        idle_workers=remaining,
    )


def completion_worker_target(demand: FleetDemand) -> int:
    """Allocate idle workers proportionally to live completion demand.

    The allocator is work-conserving and derived from current queue figures:
    - no completion demand consumes no completion workers;
    - no production demand lets completion consume the idle fleet;
    - when three or more PRs need completion, reserve up to 90% of idle slots;
    - smaller queues still use proportional allocation;
    - any non-empty completion queue gets at least one worker when capacity exists;
    - assignments never exceed either completion queue depth or idle capacity.
    """
    if demand.completion == 0 or demand.idle_workers == 0:
        return 0
    if demand.production == 0:
        return min(demand.completion, demand.idle_workers)

    proportional = math.ceil(demand.idle_workers * demand.completion_share)
    if demand.completion >= 3:
        proportional = max(proportional, math.ceil(demand.idle_workers * 0.90))
    return min(demand.completion, demand.idle_workers, max(1, proportional))


def production_worker_target(demand: FleetDemand) -> int:
    """Return idle capacity left for fresh implementation work."""
    return max(0, demand.idle_workers - completion_worker_target(demand))


def guaranteed_lane_slots(
    *,
    waiting_review: int,
    review_cap: int,
    waiting_findings: int,
    findings_cap: int,
    waiting_implement: int,
    implement_cap: int,
) -> int:
    """Slots guaranteed to higher-priority lanes before normal repairs.

    Derivation order is review first, then findings, then normal
    implementation refill: each lane is guaranteed its waiting demand up to
    its existing cap, ``min(waiting, cap)``. Main-breakage intake is part of
    implementation waiting and ranks first inside that lane by the existing
    candidate order; main-breakage repairs are handled before this guarantee
    is subtracted (see ``factory_work_policy_wip.budgets``). Repairs receive
    only capacity remaining after these guarantees -- never a carve-out taken
    off the top -- so elastic repair capacity cannot starve other delivery.

    Raises:
        ValueError: If any input is negative.
    """
    counts = {
        "waiting_review": waiting_review,
        "review_cap": review_cap,
        "waiting_findings": waiting_findings,
        "findings_cap": findings_cap,
        "waiting_implement": waiting_implement,
        "implement_cap": implement_cap,
    }
    for name, value in counts.items():
        if value < 0:
            raise ValueError(f"guaranteed lane {name} cannot be negative")
    return (
        min(waiting_review, review_cap)
        + min(waiting_findings, findings_cap)
        + min(waiting_implement, implement_cap)
    )


def repair_worker_target(
    *,
    waiting_repair: int,
    idle_slots: int,
    ceiling: int,
    hard_ceiling: int,
    guaranteed_slots: int = 0,
) -> int:
    """Return new CI-repair slots justified by live queue depth and idle capacity.

    Work-conserving counterpart of ``completion_worker_target``, following the
    same pattern (pure function, bounded by queue depth and idle capacity,
    zero queue -> zero) without its proportional share: a red queue must not
    starve behind the old static repair cap while capacity sits idle, and
    repair is completion-stage work already sized upstream by the completion
    allocator. The caller passes ``ceiling`` and ``hard_ceiling`` as remaining
    headroom (configured caps minus repairs already holding leases), so:

    - no waiting repairs or no idle slots -> 0 new slots;
    - otherwise ``min(waiting_repair, max(0, idle_slots - guaranteed_slots),
      ceiling, hard_ceiling)`` where ``guaranteed_slots`` comes from
      ``guaranteed_lane_slots`` for the lanes ahead of normal repairs.

    ``ceiling`` is the operator setting (``FACTORY_WIP_REPAIR``) read as a
    maximum, never a guarantee; ``hard_ceiling`` is the review WIP cap as a
    sanity bound no derivation may cross.

    Raises:
        ValueError: If any input is negative.
    """
    counts = {
        "waiting_repair": waiting_repair,
        "idle_slots": idle_slots,
        "ceiling": ceiling,
        "hard_ceiling": hard_ceiling,
        "guaranteed_slots": guaranteed_slots,
    }
    for name, value in counts.items():
        if value < 0:
            raise ValueError(f"repair {name} cannot be negative")
    if waiting_repair == 0 or idle_slots == 0:
        return 0
    remainder = max(0, idle_slots - guaranteed_slots)
    return min(waiting_repair, remainder, ceiling, hard_ceiling)
