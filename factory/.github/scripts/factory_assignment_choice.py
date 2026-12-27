"""Deterministic next-candidate and Jev outcome accounting for assignment.

Kept beside the controller so the scan bound and the influence report stay one
testable unit. Liveness and strike-retry exclusion are injected: they read live
GitHub state and remain the controller's authority.
"""

from __future__ import annotations

import sys
from collections.abc import Callable

import factory_assign_trace as trace
from factory_work_policy import Candidate, candidate_is_independent_for_worker

SCAN_LIMIT = 8


type ReviewReader = Callable[[list[Candidate]], list[Candidate]]


def bound_review_reads(resolve: ReviewReader, limit: int) -> ReviewReader:
    """Retain the per-assignment contributor read budget on the lazy path."""
    remaining = limit

    def read(rows: list[Candidate]) -> list[Candidate]:
        nonlocal remaining
        if remaining == 0:
            return []
        remaining -= 1
        return resolve(rows)

    return read


def live_candidate(
    candidate: Candidate,
    worker: str,
    *,
    is_live: Callable[[Candidate], bool],
    resolve_review: ReviewReader | None,
) -> Candidate | None:
    """Check live CI first; never admit a review before resolving its lineage."""
    if not is_live(candidate):
        trace.skip(candidate.number, "blocked, ready, or waiting on CI")
        return None
    if resolve_review is None or candidate.kind != "pr" or candidate.stage != "factory:review":
        return candidate
    resolved = resolve_review([candidate])
    if not resolved:
        trace.skip(candidate.number, "review lineage incomplete or read budget reached")
        return None
    if not candidate_is_independent_for_worker(resolved[0], worker):
        trace.skip(candidate.number, "reviewer contributed to the change")
        return None
    return resolved[0]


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
    baseline = first_live_candidate(canonical, worker, is_live=is_live, is_excluded=is_excluded)
    influenced = baseline is None or baseline.number != assigned.number
    print(
        f"[factory-controller] Jev RESULT worker={worker} assigned=pr "
        f"#{assigned.number} action={action} "
        f"canonical=#{baseline.number if baseline is not None else 'none'} "
        f"influenced={'yes' if influenced else 'no'}",
        file=sys.stderr,
    )
