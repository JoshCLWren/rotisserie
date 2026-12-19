"""Authorize a semantic review verdict against the live target lease.

Split out of ``factory-review-controller.py``, which may only shrink
(its cap is derived from the base ref by ``scripts/check_file_size.py``).
The controller owns the GitHub reads; this
module owns only the lease decision so it can be tested in isolation.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any


def validate_review_lease(
    pr_number: int,
    worker: str,
    pr: dict[str, Any],
    *,
    labels_of: Callable[[dict[str, Any]], set[str]],
    is_owned: Callable[[int, str], bool],
) -> dict[str, Any] | None:
    """Reject review state changes not backed by the current worker lease.

    Returns ``{"status": "already-ready"}`` when the PR has already been
    promoted to ``factory:ready`` by another process — a normal race between
    the work controller assignment and the review session start. In that case
    the caller must skip the review instead of crashing.

    A review session may also rewrite its own stage label while it runs: the
    adopter label rules (and prompt-influenced models) can move a reviewed PR
    to ``factory:changes-requested`` before the verdict reaches the controller.
    The live owner label is the lease, so a verdict from the worker that still
    exclusively owns the target is authorized even after that stage move. A
    released or foreign-owned target is still rejected.
    """
    if str(pr.get("state")) != "OPEN":
        raise RuntimeError(f"PR #{pr_number} is not open")
    labels = labels_of(pr)
    if "factory:review" in labels:
        if f"factory:{worker}" not in labels or not is_owned(pr_number, worker):
            raise RuntimeError(f"PR #{pr_number} is not exclusively leased to Factory {worker}")
        return None
    if "factory:ready" in labels:
        return {"status": "already-ready"}
    if is_owned(pr_number, worker):
        # The lease owner moved the stage itself while reviewing. Its verdict
        # describes the current commit it was assigned; accept it and let the
        # verdict record the truthful next stage.
        return None
    raise RuntimeError(f"PR #{pr_number} is not in factory:review")
