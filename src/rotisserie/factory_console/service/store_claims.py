"""Store claims as ``baste ready`` and ``baste why`` both read them.

A claim holds its targets until it is released or reconciled, expired or not.
Only a live claim is open work: ``active`` is the store's own answer on its own
clock, the same predicate the dispatcher counts and admits with.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

Leases = dict[int, dict[str, object]]


@dataclass(frozen=True)
class Claims:
    """The target leases, or why they could not be read."""

    leases: Leases = field(default_factory=dict)
    problem: str = ""


def active_leases(repository: str) -> tuple[Leases, str]:
    """Read the shared ledger, never infer that a missing reader means no leases."""
    from rotisserie.factory_console.service import sync  # sync imports queue, which imports this

    ledger, problem = sync.load_ledger()
    if ledger is None:
        return {}, problem
    try:
        rows: list[dict[str, Any]] = ledger.list_leases(repository)
        leases = target_leases(repository, rows)
    except Exception as exc:
        return {}, f"store lease state unavailable ({type(exc).__name__})"
    return leases, ""


def target_leases(repository: str, rows: list[dict[str, Any]]) -> Leases:
    """Decode the target keyed row, not the other targets in a claim payload."""
    prefix = f"factory-lease-v1:{repository}:target:"
    leases: Leases = {}
    for row in rows:
        key = row.get("key")
        if not isinstance(key, str) or not key.startswith(prefix):
            continue  # Worker rows share target lists, but are not target leases.
        number_text = key.removeprefix(prefix)
        if not number_text.isascii() or not number_text.isdecimal():
            raise ValueError("store ledger returned an invalid target lease key")
        number = int(number_text)
        if number <= 0 or number in leases:
            raise ValueError("store ledger returned a duplicate or invalid target")
        # Expired rows stay visible; ``holding`` says which ones still hold their target.
        leases[number] = {
            "claim_id": str(row.get("claim_id", "")),
            "worker": str(row.get("worker", "")),
            "operation": str(row.get("operation", "")),
            "expires_at": str(row.get("expires_at", "")),
            "active": row.get("active") is True,
            "wip": row.get("wip") is True,
        }
    return leases


def holding(leases: Mapping[int, dict[str, object]]) -> dict[int, dict[str, object]]:
    """The leases that hold their target: an expired one holds nothing."""
    return {n: lease for n, lease in leases.items() if lease.get("active") is not False}


def live_external_wip(leases: Mapping[int, Mapping[str, object]]) -> int:
    """Live outside claims that are open PR work, each claim counted once."""
    return len(
        {
            str(value["claim_id"])
            for value in leases.values()
            if str(value.get("operation", "")).startswith("external:")
            and value.get("wip") is True
            and value.get("active") is True
        }
    )


def held_text(numbers: Iterable[int]) -> str:
    return "Existing or unreconciled store lease on " + ", ".join(f"#{n}" for n in numbers)
