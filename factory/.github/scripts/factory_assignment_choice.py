"""Deterministic next-candidate and Jev outcome accounting for assignment.

Kept beside the controller so the scan bound and the influence report stay one
testable unit. Liveness and strike-retry exclusion are injected: they read live
GitHub state and remain the controller's authority.
"""

from __future__ import annotations

import sys
from collections.abc import Callable

from factory_work_policy import Candidate

SCAN_LIMIT = 8


def first_live_candidate(
    candidates: list[Candidate],
    worker: str,
    *,
    is_live: Callable[[Candidate], bool],
    is_excluded: Callable[[int, str], bool],
) -> Candidate | None:
    """Return the candidate the deterministic controller would lease next.

    The scan is bounded to the decision window so influence accounting cannot
    turn one assignment into an unbounded API walk.
    """
    for candidate in candidates[:SCAN_LIMIT]:
        if not is_live(candidate):
            continue
        if candidate.kind == "issue" and is_excluded(candidate.number, worker):
            continue
        return candidate
    return None


def log_completion_result(
    assigned: Candidate,
    canonical: list[Candidate],
    worker: str,
    action: str,
    *,
    is_live: Callable[[Candidate], bool],
    is_excluded: Callable[[int, str], bool],
) -> None:
    """Record whether the promoted action changed the deterministic lease."""
    baseline = first_live_candidate(
        canonical, worker, is_live=is_live, is_excluded=is_excluded
    )
    influenced = baseline is None or baseline.number != assigned.number
    print(
        f"[factory-controller] Jev RESULT worker={worker} assigned=pr "
        f"#{assigned.number} action={action} "
        f"canonical=#{baseline.number if baseline is not None else 'none'} "
        f"influenced={'yes' if influenced else 'no'}",
        file=sys.stderr,
    )
