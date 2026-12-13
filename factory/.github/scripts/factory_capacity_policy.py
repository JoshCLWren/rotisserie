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
    single gate shared by dispatch, assignment, and completion drain whenever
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
