"""Per-job timing attribution over ci-stats' decomposed sample.

The aggregate behind the critical-path figures cannot say which job class
owns the time, so targetable CI-speed work needs this breakdown: for each
job name, the median duration over sampled (decomposed) runs, how many of
those runs contained the job, and that count as a share. Ranked by median
descending (name as tie-break); text output shows the top ``TOP_JOB_COUNT``
and JSON carries the full ranked list.

Aggregation reuses the jobs ci-stats already fetches per run for
decomposition — samples are ``(run_id, timed jobs)`` pairs, so this adds no
API calls. A name appearing twice in one run contributes both durations to
its median (the same occurrences runner-minutes sums) but counts once
toward ``runs``.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from statistics import median
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from rotisserie.factory_console.service.ci_stats import CiJob

# Text rows shown by ``baste ci-stats``; JSON always carries the full list.
TOP_JOB_COUNT = 8


@dataclass(frozen=True)
class JobTiming:
    """One job name's median duration and presence over decomposed runs."""

    name: str
    median_seconds: float
    runs: int  # distinct decomposed runs containing this job name
    share: float  # runs / decomposed runs

    def to_dict(self) -> dict[str, object]:
        """Plain-data view for the command's JSON output."""
        return {
            "name": self.name,
            "median_seconds": self.median_seconds,
            "runs": self.runs,
            "share": self.share,
        }


def build_job_stats(
    samples: Sequence[tuple[int, Sequence[CiJob]]],
    *,
    decomposed: int,
) -> tuple[JobTiming, ...]:
    """Rank job names by median duration over the decomposed sample."""
    durations: dict[str, list[float]] = {}
    runs: dict[str, set[int]] = {}
    for run_id, jobs in samples:
        for job in jobs:
            if job.duration_seconds is None:
                continue
            durations.setdefault(job.name, []).append(job.duration_seconds)
            runs.setdefault(job.name, set()).add(run_id)
    stats = [
        JobTiming(
            name=name,
            median_seconds=float(median(values)),
            runs=len(runs[name]),
            share=len(runs[name]) / decomposed if decomposed else 0.0,
        )
        for name, values in durations.items()
    ]
    return tuple(sorted(stats, key=lambda job: (-job.median_seconds, job.name)))
