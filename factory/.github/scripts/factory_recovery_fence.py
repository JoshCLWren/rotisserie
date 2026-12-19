"""Serialize trusted repair with the same target lease that workers and clients acquire."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager

import factory_state_ledger as ledger


@contextmanager
def reserve(repo: str, number: int) -> Iterator[Callable[[], bool]]:
    token = ledger.acquire_operation_lease(repo, "blocked-recovery", number) if ledger.enabled() else None
    if not token:
        yield lambda: False
        return

    def owns() -> bool:
        row = ledger.target_lease(repo, number)
        return bool(row and row.get("claim_id") == token)

    try:
        yield owns
    finally:
        ledger.release_operation_lease(repo, number, token, "blocked recovery finished")
