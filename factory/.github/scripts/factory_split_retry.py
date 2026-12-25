"""Pure split-retry policy over the trusted, already parsed custody history."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any

RETRY_SECONDS = 6 * 3600
START_SECONDS = 20 * 60
MAX_SENDS = 12
MISSING_SECONDS = 3600


def retry_due(
    history: Mapping[str, Any],
    tries: Sequence[datetime],
    rejected: int,
    now: datetime,
    *,
    max_dispatches: int,
    accepted_absent: bool = False,
) -> tuple[bool, int]:
    """Decide whether another bounded dispatch is due; retain observed run count."""
    if len(tries) >= MAX_SENDS:
        return False, 0
    runs = history["runs"]
    if history.get("done_at") or history.get("children"):
        return False, len(runs)
    missing: set[int] = set()
    if accepted_absent and len(tries) >= len(runs) and all(run["end"] for run in runs):
        # A completed, uniquely paired trusted handoff has a claim/release
        # epoch in the dispatch window. Wait for the normal Entry persister.
        first = int(min(tries).timestamp())
        cutoff = int(now.timestamp()) - MISSING_SECONDS
        missing = {
            index
            for index, run in enumerate(runs)
            if run["end"] == "handoff"
            and first <= int(run["claim_epoch"]) <= int(run["handoff_epoch"]) <= cutoff
        }
    used = sum(
        run["end"] != "store-failed" and index not in missing for index, run in enumerate(runs)
    )
    if used >= max_dispatches:
        return False, len(runs)
    since = now - tries[-1]
    if len(tries) > len(runs):
        return since >= timedelta(seconds=START_SECONDS), len(runs)
    retryable = bool(runs) and (
        runs[-1].get("end") in {"rejected", "store-failed"} or len(runs) - 1 in missing
    )
    retry = retryable or rejected >= len(runs) or since >= timedelta(seconds=RETRY_SECONDS)
    return retry, len(runs)
