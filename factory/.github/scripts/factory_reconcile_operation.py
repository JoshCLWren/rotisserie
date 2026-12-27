"""Explicit controller reconciliation operation fence; never a review/merge authority.

Only a trusted caller that already verified its immutable runtime may invoke
the separate owned operation entrypoint. The ordinary dispatcher still
uses the unowned path. No CLI or workflow is activated here.
"""
from __future__ import annotations

import re
import time
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

HOLDER = "self-host-reconcile"
TTL = 900
WINDOW = 600
MIN_WRITE_TTL = 180
SHA = re.compile(r"[0-9a-f]{40}")
TOKEN = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")


class Refused(RuntimeError):
    """Operation lost its scope, lease or required read authority."""


@dataclass(frozen=True)
class Snapshot:
    head: str
    branch: str
    linked: int | None
    opened: bool
    unowned: bool
    held: bool = False


@dataclass(frozen=True)
class Operation:
    repo: str
    pr: int
    snapshot: Snapshot
    tokens: tuple[tuple[int, str], ...]
    deadline: float
    read: Any
    ledger: Any

    def validate(self, repo: str, pr: int) -> None:
        if repo != self.repo or pr != self.pr:
            raise Refused("operation target changed")
        if time.monotonic() >= self.deadline:
            raise Refused("operation deadline expired")
        try:
            from factory_state_ledger_core import _target_key

            if not self.ledger.enabled():
                raise Refused("required store unavailable")
            before = self.read()
            if before.held:
                raise Refused("PR or linked issue has an execution hold")
            if before != self.snapshot or not before.opened or not before.unowned:
                raise Refused("PR head, linkage, state or ownership changed")
            targets = {self.pr, before.linked} if before.linked is not None else {self.pr}
            if {n for n, _ in self.tokens} != targets or len(self.tokens) != len(targets):
                raise Refused("operation target coverage changed")
            expiries = []
            for number, token in self.tokens:
                observed = time.monotonic()
                row = self.ledger.target_lease(repo, number)
                remaining = row.get("remaining_seconds") if row else None
                if (not row or row.get("claim_id") != token
                        or row.get("key") != _target_key(repo, number)
                        or row.get("operation") != HOLDER or row.get("worker") != ""
                        or row.get("active") is not True or row.get("targets") != [number]
                        or type(remaining) is not int or remaining < MIN_WRITE_TTL):
                    raise Refused(f"operation lease lost for #{number}")
                expiries.append(observed + remaining)
            if self.read() != before:
                raise Refused("PR changed")
            if time.monotonic() + MIN_WRITE_TTL >= min(self.deadline, *expiries):
                raise Refused("PR changed or operation window too short")
        except Refused:
            raise
        except Exception as exc:
            raise Refused(f"claim or target state unreadable ({type(exc).__name__})") from exc


_current: ContextVar[Operation | None] = ContextVar("reconcile_operation", default=None)


def reason(repo: str, pr: int, unowned: Any) -> str | None:
    """The ordinary path always invokes its existing authoritative claim gate."""
    operation = _current.get()
    if operation is None:
        return unowned()
    try:
        operation.validate(repo, pr)
    except Refused as exc:
        return str(exc)
    return None


def guarded_attempt(call: Any, *, repo: str, mutates: bool) -> Any:
    """Re-read the operation fence before each actual GitHub write attempt."""
    operation = _current.get()
    if operation is not None and mutates:
        operation.validate(repo, operation.pr)
    return call()


def run(*, repo: str, pr: int, expected_head: str, read: Any, ledger: Any,
        reconcile: Any) -> dict[str, Any]:
    """Acquire and release ordinary target operation leases; reconcile once."""
    if _current.get() is not None:
        raise Refused("nested reconcile operation is forbidden")
    if type(pr) is not int or pr <= 0 or not SHA.fullmatch(expected_head):
        raise ValueError("exact PR and head required")
    if not ledger.enabled():
        return {"pr": pr, "status": "owned", "reason": "required store unavailable"}
    snapshot = read()
    if snapshot.held:
        return {"pr": pr, "status": "owned", "reason": "PR or linked issue has an execution hold"}
    if snapshot.head != expected_head or not snapshot.opened or not snapshot.unowned:
        return {"pr": pr, "status": "owned", "reason": "PR head/state/ownership changed"}
    targets = sorted({pr, snapshot.linked} if snapshot.linked is not None else {pr})
    held: list[tuple[int, str]] = []
    deadline = time.monotonic() + WINDOW
    try:
        for number in targets:
            token = ledger.acquire_operation_lease(repo, HOLDER, number, ttl=TTL)
            if not isinstance(token, str) or not TOKEN.fullmatch(token):
                raise Refused(f"operation lease not acquired for #{number}")
            held.append((number, token))
        operation = Operation(repo, pr, snapshot, tuple(held), deadline, read, ledger)
        operation.validate(repo, pr)
        reset = _current.set(operation)
        try:
            result = reconcile(pr)
            operation.validate(repo, pr)
            return result
        finally:
            _current.reset(reset)
    except Refused as exc:
        return {"pr": pr, "status": "owned", "reason": str(exc)}
    finally:
        failed = []
        for number, token in reversed(held):
            try:
                released = ledger.release_operation_lease(repo, number, token, "reconcile-operation-finished")
            except Exception:
                released = False
            if not released:
                failed.append(number)
        if failed:
            raise Refused(f"operation lease release not confirmed: {failed}")
