"""Lease-first ownership lookup: the durable factory store owns lease truth.

Owner labels are a projection of store leases (written on claim for human
and UI visibility), never proof of ownership on their own. Every ownership
*decision* reader consults this module instead of reading the owner label:

- ``store``: the store is configured in this process and answered.
  ``row`` is the ``factory_state_ledger.target_lease`` row, or ``None``
  when the store authoritatively says the target is free. An empty store
  wins over any owner label, and a store-only claim (outside claims set
  no owner label) is visible exactly like a labeled one.
- ``label``: the store is not configured in this process -- the
  ``consulted is False`` case ``factory_branch_sync`` already annotates.
  Callers fall back to owner labels exactly as before.
- ``unavailable``: the store is configured but the read failed. Gating
  and fencing callers must fail closed (see ``must_hold`` /
  ``foreign_holder`` / ``any_holder``); display callers may fall back to
  labels and must say the store was not consulted.

Claiming itself is unchanged: writers still acquire store leases through
the ledger's atomic batches and project owner labels afterwards.
"""

from __future__ import annotations

import os
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol

STORE = "store"
LABEL = "label"
UNAVAILABLE = "unavailable"


class Ledger(Protocol):
    """The slice of ``factory_state_ledger`` this lookup needs."""

    def target_lease(self, repo: str, number: int) -> Mapping[str, Any] | None: ...


@dataclass(frozen=True)
class Lookup:
    """One lease-first answer: which source decided, and the store row if it did."""

    source: str  # STORE | LABEL | UNAVAILABLE
    row: Mapping[str, Any] | None = None
    error: str = ""

    @property
    def consulted(self) -> bool:
        """True only when a configured store answered (branch-sync semantics)."""
        return self.source == STORE


def store_configured(env: Mapping[str, str] | None = None) -> bool:
    """Whether this process was given the factory store (branch-sync's gate)."""
    values = os.environ if env is None else env
    return bool(values.get("FACTORY_TURSO_URL") or values.get("FACTORY_STATE_SQLITE"))


def _configured(ledger: Ledger | None, configured: bool | None) -> bool:
    if configured is not None:
        return configured
    if ledger is not None and hasattr(ledger, "enabled"):
        return bool(ledger.enabled())  # type: ignore[attr-defined]
    return store_configured()


def _default_ledger() -> Ledger:
    import factory_state_ledger as ledger

    return ledger


def lookup(
    repo: str,
    number: int,
    *,
    ledger: Ledger | None = None,
    configured: bool | None = None,
) -> Lookup:
    """Who holds ``number`` now: the store lease when configured, else unconsulted.

    Tests inject a fake ``ledger``; production imports the trusted ledger.
    A configured-but-unreadable store is ``UNAVAILABLE``, never silently
    downgraded to the label fallback.
    """
    if not _configured(ledger, configured):
        return Lookup(LABEL)
    try:
        active = ledger if ledger is not None else _default_ledger()
        row = active.target_lease(repo, number)
    except Exception as exc:
        return Lookup(UNAVAILABLE, error=f"{type(exc).__name__}: {exc}")
    return Lookup(STORE, row if isinstance(row, Mapping) else None)


def store_holders(
    repo: str,
    numbers: Iterable[int],
    *,
    ledger: Ledger | None = None,
    configured: bool | None = None,
) -> tuple[str, dict[int, Mapping[str, Any] | None], str]:
    """``(source, {number: lease row or None}, error)`` for a batch of targets.

    One ``list_leases`` read when the ledger offers it, per-target reads
    otherwise. Only the ``STORE`` source carries a usable mapping.
    """
    wanted = {number: None for number in sorted(set(numbers))}
    if not _configured(ledger, configured):
        return LABEL, {}, ""
    try:
        active = ledger if ledger is not None else _default_ledger()
        list_leases = getattr(active, "list_leases", None)
        if list_leases is not None:
            prefix = f"factory-lease-v1:{repo}:target:"
            for row in list_leases(repo):
                key = str(row.get("key") or "")
                tail = key.removeprefix(prefix)
                if (
                    key.startswith(prefix)
                    and tail.isdecimal()
                    and int(tail) in wanted
                    and row.get("active") is not False
                ):
                    wanted[int(tail)] = row
        else:
            for number in wanted:
                wanted[number] = active.target_lease(repo, number)
    except Exception as exc:
        return UNAVAILABLE, {}, f"{type(exc).__name__}: {exc}"
    return STORE, wanted, ""


def worker_holds(row: Mapping[str, Any] | None, worker: str | int) -> bool:
    """Whether a store lease row is this factory worker's claim."""
    return bool(row) and str(row.get("worker") or "") == str(worker)


def must_hold(lookup: Lookup, worker: str | int, owner_labels: Iterable[str]) -> bool:
    """Whether ``worker`` is the proven holder (label rule only when unconsulted)."""
    if lookup.source == UNAVAILABLE:
        return False
    if lookup.consulted:
        return worker_holds(lookup.row, worker)
    return set(owner_labels) == {f"factory:{worker}"}


def foreign_holder(lookup: Lookup, worker: str | int, owner_labels: Iterable[str]) -> bool:
    """Whether someone other than ``worker`` holds it (or ownership is unreadable)."""
    if lookup.source == UNAVAILABLE:
        return True
    if lookup.consulted:
        return bool(lookup.row) and not worker_holds(lookup.row, worker)
    return any(label != f"factory:{worker}" for label in owner_labels)


def any_holder(lookup: Lookup, owner_labels: Iterable[str]) -> bool:
    """Whether anyone holds it (or ownership is unreadable, so assume held)."""
    if lookup.source == UNAVAILABLE:
        return True
    if lookup.consulted:
        return lookup.row is not None
    return bool(set(owner_labels))


def describe(row: Mapping[str, Any] | None) -> str | None:
    """The holder in words, with ``factory_branch_sync.StoreLeases``'s spelling."""
    if not row:
        return None
    if row.get("worker"):
        return f"worker {row['worker']}"
    return f"operation {row.get('operation') or 'unknown'}"
