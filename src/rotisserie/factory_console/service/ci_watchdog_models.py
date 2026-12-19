"""Data models and constants for the CI watchdog.

Split from ``ci_watchdog`` so each module stays under the repository's
500-line source limit; ``ci_watchdog`` re-exports these names.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass

DEFAULT_STALLED_MINUTES = 30
DEFAULT_GHOST_MINUTES = 30

PROBLEM_MISSING = "missing"
PROBLEM_CANCELLED = "cancelled"
PROBLEM_FAILED = "failed"
PROBLEM_STALLED = "stalled"
PROBLEM_UNKNOWN = "unknown"
PROBLEM_ORDER = (
    PROBLEM_MISSING,
    PROBLEM_CANCELLED,
    PROBLEM_FAILED,
    PROBLEM_STALLED,
    PROBLEM_UNKNOWN,
)


@dataclass(frozen=True)
class WatchedPR:
    number: int
    title: str
    url: str
    head_sha: str
    head_branch: str
    head_repo: str
    draft: bool
    labels: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True)
class CIProblem:
    pr: int
    title: str
    url: str
    head_sha: str
    head_branch: str
    head_repo: str
    problem: str  # missing | cancelled | failed | stalled | unknown
    check_name: str
    check_status: str
    check_conclusion: str
    check_url: str
    age_seconds: int | None = None
    retriggerable: bool = False
    action: str = ""

    @property
    def head_short(self) -> str:
        return self.head_sha[:8]

    def to_dict(self) -> dict[str, object]:
        return {**asdict(self), "head_short": self.head_short}


@dataclass(frozen=True)
class GhostRun:
    id: int
    workflow: str
    workflow_file: str
    event: str
    status: str
    conclusion: str
    branch: str
    head_sha: str
    created_at: str
    url: str
    age_seconds: int

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True)
class WatchdogReport:
    prs: tuple[CIProblem, ...]
    ghost_runs: tuple[GhostRun, ...]
    scanned_prs: int = 0
    stalled_minutes: int = DEFAULT_STALLED_MINUTES
    ghost_minutes: int = DEFAULT_GHOST_MINUTES

    @property
    def retriggerable(self) -> tuple[CIProblem, ...]:
        return tuple(row for row in self.prs if row.retriggerable)

    def counts(self) -> dict[str, int]:
        counts = {name: 0 for name in PROBLEM_ORDER}
        for row in self.prs:
            counts[row.problem] = counts.get(row.problem, 0) + 1
        counts["problems"] = len(self.prs)
        counts["ghost_runs"] = len(self.ghost_runs)
        counts["retriggerable"] = len(self.retriggerable)
        counts["scanned_prs"] = self.scanned_prs
        return counts

    def to_dict(self) -> dict[str, object]:
        return {
            "counts": self.counts(),
            "stalled_minutes": self.stalled_minutes,
            "ghost_minutes": self.ghost_minutes,
            "problems": [row.to_dict() for row in self.prs],
            "ghost_runs": [row.to_dict() for row in self.ghost_runs],
        }


@dataclass(frozen=True)
class RetriggerAction:
    pr: int
    head_branch: str
    workflow: str
    ok: bool
    text: str

    def to_dict(self) -> dict[str, object]:
        return asdict(self)
