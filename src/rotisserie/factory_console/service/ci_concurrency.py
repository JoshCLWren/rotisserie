"""Concurrency reconstruction over ci-stats' sampled runs.

The sampled concurrent median says how many other sampled runs were alive
when a typical run started; capacity decisions need the whole curve: the
maximum simultaneous runs, how the sampled window's time splits across
0..5 and 6+ active runs, and how many sampled runs started while six or
more were already active. This module reconstructs that curve from the
timestamps ci-stats already fetched — no extra API calls.

An interval is half-open ``[created_at, updated_at)``: a run ending at the
exact instant another starts does not overlap it, and a zero-duration run
is active at no instant. The window is ``[min start, max effective end]``
over usable intervals; bucket seconds partition it exactly, so the
reported percentages are unrounded floats summing to 100 within float
error (text rendering rounds to one decimal and may sum 99.9-100.1).

Censoring is honest: a run that has not completed has no true end, so its
interval is censored at the latest ``updated_at`` observed anywhere in the
sample — the read-time activity bound — never extrapolated beyond
observed timestamps. Late-window concurrency involving such runs is
therefore a floor, and the count travels in the output as
``censored_runs``. (ci-stats' sample is completed-only today, so the
command reports zero censored runs; the field exists so a future sample
change cannot silently mislead.) Intervals with missing timestamps, or a
completed interval ending before it starts, are unusable and skipped.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from statistics import median

from rotisserie.factory_console.service.workflow_runs import WorkflowRun, moment

# Buckets are 0..5 active runs plus one saturated bucket at this count or
# more; a start counts as blocked-behind-saturation at the same threshold.
SATURATED_AT = 6
BUCKET_COUNT = SATURATED_AT + 1


@dataclass(frozen=True)
class ConcurrencyHistogram:
    """Time-share curve of sampled-run concurrency over the sample window."""

    max_concurrent: int
    time_share_percent: tuple[float, ...]  # BUCKET_COUNT entries, 0..5 then 6+
    starts_at_or_above_cap: int  # sampled starts with >= SATURATED_AT already active
    window_seconds: float
    censored_runs: int  # in-flight runs censored at the latest sampled timestamp

    def to_dict(self) -> dict[str, object]:
        """Plain-data view for the command's JSON output."""
        labels = [str(count) for count in range(SATURATED_AT)] + [f"{SATURATED_AT}+"]
        return {
            "max_concurrent": self.max_concurrent,
            "time_share_percent": dict(zip(labels, self.time_share_percent, strict=True)),
            f"starts_at_or_above_{SATURATED_AT}": self.starts_at_or_above_cap,
            "window_seconds": self.window_seconds,
            "censored_runs": self.censored_runs,
        }


def concurrent_median(runs: Sequence[WorkflowRun]) -> float | None:
    """Median count of other sampled runs alive at each run's creation.

    Computed only from the already-fetched sample intervals (successful
    first-attempt runs), so it needs no extra calls; it is a lower bound
    on true CI concurrency, which also includes filtered-out runs. (Moved
    here from ``ci_stats`` unchanged when the histogram landed beside it:
    both figures describe the same reconstructed intervals, though the
    median keeps its inclusive-endpoint counting.)
    """
    intervals: list[tuple[datetime, datetime]] = []
    for run in runs:
        created = moment(run.created_at)
        updated = moment(run.updated_at)
        if created is not None and updated is not None:
            intervals.append((created, updated))
    if len(intervals) < 2:
        return None
    counts = [
        sum(1 for start, end in intervals if start <= created <= end) - 1
        for created, _updated in intervals
    ]
    return float(median([float(count) for count in counts]))


def _intervals(runs: Sequence[WorkflowRun]) -> list[tuple[datetime, datetime, bool]]:
    """Usable ``(start, effective_end, censored)`` intervals over the sample."""
    parsed = [
        (moment(run.created_at), moment(run.updated_at), run.status == "completed") for run in runs
    ]
    censor_at = max(
        (updated for _created, updated, _done in parsed if updated is not None),
        default=None,
    )
    intervals: list[tuple[datetime, datetime, bool]] = []
    for created, updated, completed in parsed:
        if created is None:
            continue
        if completed:
            if updated is None or updated < created:
                continue
            intervals.append((created, updated, False))
        elif censor_at is not None and censor_at >= created:
            intervals.append((created, censor_at, True))
    return intervals


def build_concurrency_histogram(runs: Sequence[WorkflowRun]) -> ConcurrencyHistogram | None:
    """Reconstruct sampled-run concurrency over time; None if nothing usable.

    ``starts_at_or_above_cap`` counts a sampled start when at least
    ``SATURATED_AT`` other sampled runs were already active at that
    instant (started strictly before it and not yet ended, under the
    half-open convention), so runs starting together, or exactly as
    others end, never count each other.
    """
    intervals = _intervals(runs)
    if not intervals:
        return None
    window_seconds = (
        max(end for _start, end, _censored in intervals)
        - min(start for start, _end, _censored in intervals)
    ).total_seconds()
    deltas: dict[datetime, int] = {}
    for start, end, _censored in intervals:
        deltas[start] = deltas.get(start, 0) + 1
        deltas[end] = deltas.get(end, 0) - 1
    bucket_seconds = [0.0] * BUCKET_COUNT
    active = 0
    max_concurrent = 0
    previous: datetime | None = None
    for moment_at in sorted(deltas):
        if previous is not None and moment_at > previous:
            bucket_seconds[min(active, SATURATED_AT)] += (moment_at - previous).total_seconds()
            max_concurrent = max(max_concurrent, active)
        active += deltas[moment_at]
        previous = moment_at
    shares = tuple(
        100.0 * seconds / window_seconds if window_seconds > 0 else 0.0
        for seconds in bucket_seconds
    )
    starts = 0
    for index, (start, _end, _censored) in enumerate(intervals):
        already_active = sum(
            1
            for other, (other_start, other_end, _other_censored) in enumerate(intervals)
            if other != index and other_start < start and other_end > start
        )
        if already_active >= SATURATED_AT:
            starts += 1
    return ConcurrencyHistogram(
        max_concurrent=max_concurrent,
        time_share_percent=shares,
        starts_at_or_above_cap=starts,
        window_seconds=window_seconds,
        censored_runs=sum(1 for _start, _end, censored in intervals if censored),
    )
