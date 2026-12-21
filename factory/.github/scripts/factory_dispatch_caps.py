#!/usr/bin/env python3
"""Per-source dispatch caps applied after eligibility filters, before global ceilings.

Filter-then-cap: the dispatcher fetches a generous bounded offer window,
runs the credential, quota, health and budget filters over the whole
window, ranks the survivors, and only then applies caps. This stage
derives each source's share for this batch from signals that already
exist in the factory store and the checked-in source budgets:

- store provider budget (``factory_provider_budget`` via ``budget_usage``):
  remaining concurrency (``concurrency_limit`` minus active reservations)
  and remaining daily dispatches (``daily_limit`` minus assigned today);
- checked-in daily budgets (``factory_source_budget.load_budgets``, which
  merges the hard code-level caps): cap minus used today;
- checked-in per-source concurrency defaults
  (``factory_source_budget.SOURCE_CONCURRENCY_DEFAULTS``): default minus
  active reservations, only when the store row carries no
  ``concurrency_limit`` of its own (the operator row is the tunable knob).

A source's share is the minimum of its available signals, floored at 0,
so the hard daily caps (e.g. cloudflare-workers-ai = 1/day) win over any
larger derived store limit. Sources with no signal stay uncapped here:
their bound is the worker-slot derivation in the offer plus the global
entry ceiling downstream.

This stage is advisory pacing in the unlocked offer phase, never
admission. The atomic claim batch re-validates provider concurrency,
store daily limits and the checked-in daily caps inside the acquisition
statement (``BUDGET_GUARD`` / ``daily_cap`` in ``factory_turso_leases``),
so a stale share here can waste a dispatch attempt but can never admit a
worker beyond its source cap. When the store is unreadable this stage
derives shares from the checked-in budgets alone and passes the rest
through; the upstream source-budget filter already fails closed for
metered sources it cannot verify.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping


def derived_remaining(
    store_usage: Mapping[str, Mapping[str, object]] | None,
    used_today: Mapping[str, int] | None,
    file_caps: Mapping[str, int] | None,
) -> dict[str, int]:
    """Return ``{source: remaining dispatches this tick}`` from existing signals."""
    used = {str(source): int(count) for source, count in (used_today or {}).items()}
    remaining: dict[str, int] = {}

    def narrow(source: str, value: int) -> None:
        remaining[source] = value if source not in remaining else min(remaining[source], value)

    for source, row in (store_usage or {}).items():
        source = str(source)
        if row.get("concurrency_limit") is not None:
            narrow(
                source,
                max(0, int(str(row["concurrency_limit"])) - int(str(row.get("active") or 0))),
            )
        if row.get("daily_limit") is not None:
            narrow(source, max(0, int(str(row["daily_limit"])) - int(str(row.get("today") or 0))))
    for source, cap in (file_caps or {}).items():
        narrow(str(source), max(0, int(cap) - used.get(str(source), 0)))
    # Hard code-level daily caps win over every derived signal above.
    try:
        from factory_source_budget import HARD_FREE_SOURCE_DISPATCH_CAPS
    except Exception:  # noqa: BLE001 - staged copies may carry only this module
        hard_caps: Mapping[str, int] = {}
    else:
        hard_caps = HARD_FREE_SOURCE_DISPATCH_CAPS
    for source, cap in hard_caps.items():
        narrow(str(source), max(0, int(cap) - used.get(str(source), 0)))
    # Checked-in concurrency defaults apply only when the operator store
    # row has no concurrency_limit of its own; the row already narrowed
    # above and wins, so lanes are tuned by editing that row.
    try:
        from factory_source_budget import SOURCE_CONCURRENCY_DEFAULTS
    except Exception:  # noqa: BLE001 - staged copies may carry only this module
        concurrency_defaults: Mapping[str, int] = {}
    else:
        concurrency_defaults = SOURCE_CONCURRENCY_DEFAULTS
    for source, cap in concurrency_defaults.items():
        row = (store_usage or {}).get(str(source))
        if isinstance(row, Mapping) and row.get("concurrency_limit") is not None:
            continue
        active = int(str(row.get("active") or 0)) if isinstance(row, Mapping) else 0
        narrow(str(source), max(0, int(cap) - active))
    return remaining


def cap_workers(
    workers: list[str],
    sources: Mapping[str, str],
    shares: Mapping[str, int],
) -> tuple[list[str], list[str]]:
    """Keep at most ``shares[source]`` workers per source, preserving order."""
    kept: list[str] = []
    messages: list[str] = []
    taken: dict[str, int] = {}
    for worker in workers:
        source = sources.get(str(worker), "")
        share = shares.get(source)
        if share is not None and taken.get(source, 0) >= share:
            messages.append(
                f"Factory {worker} deferred: source {source} per-source dispatch "
                f"cap {share} reached this tick"
            )
            continue
        taken[source] = taken.get(source, 0) + 1
        kept.append(worker)
    return kept, messages


class DispatchInputError(ValueError):
    """The previous stage did not hand over a JSON worker array."""


def parse_workers(raw: str) -> list[str]:
    """Parse the worker array from the previous stage, or raise ``DispatchInputError``.

    Empty or non-JSON input means an upstream stage failed before printing its
    array (for example a store timeout in ``factory_state_operations.py rank``),
    so say that instead of surfacing a raw ``JSONDecodeError``.
    """
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as error:
        detail = (
            "empty input"
            if not raw.strip()
            else f"{error.msg} at line {error.lineno} column {error.colno}"
        )
        raise DispatchInputError(
            f"expected a JSON worker array on stdin but got {detail}; "
            "an upstream dispatch stage likely failed (see its error above)"
        ) from None
    if not isinstance(payload, list):
        raise DispatchInputError(
            f"expected a JSON worker array on stdin, got {type(payload).__name__}"
        )
    return [str(item) for item in payload]


def _store_shares(file_caps: Mapping[str, int]) -> dict[str, int]:
    """Derive shares from the store when readable, else checked-in budgets only."""
    usage: dict[str, Mapping[str, object]] | None = None
    used: dict[str, int] | None = None
    try:
        import factory_turso_core as core
        from factory_adopter import repository
        from factory_turso_operations import budget_usage, daily_usage

        if core.enabled():
            repo = repository()
            usage = budget_usage(core.store(), repo)
            used = daily_usage(repo, list(file_caps))
    except Exception:  # noqa: BLE001 - advisory stage; checked-in budgets still apply
        usage, used = None, None
    if used is None and file_caps:
        try:
            from factory_source_budget import count_dispatches, todays_entry_titles, worker_sources

            used = count_dispatches(todays_entry_titles(), worker_sources(), file_caps)
        except Exception:  # noqa: BLE001 - upstream budget filter fails closed for metered sources
            used = dict.fromkeys(file_caps, 0)
    return derived_remaining(usage, used, file_caps)


def main(argv: list[str] | None = None) -> int:
    """CLI: ``filter`` reads a JSON worker array on stdin, writes the capped array."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("filter",))
    parser.parse_args(argv)
    try:
        workers = parse_workers(sys.stdin.read())
    except DispatchInputError as error:
        print(f"::error::factory_dispatch_caps: {error}", file=sys.stderr)
        return 1
    from factory_source_budget import load_budgets
    from factory_worker_slots import all_identities

    shares = _store_shares(load_budgets())
    kept, messages = cap_workers(workers, all_identities(), shares)
    for message in messages:
        print(message, file=sys.stderr)
    print(json.dumps(kept, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    with __import__("contextlib").suppress(ImportError):
        __import__("factory_crash").install()
    raise SystemExit(main())
