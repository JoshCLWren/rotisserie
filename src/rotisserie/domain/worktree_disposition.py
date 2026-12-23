"""Conservative read-only disposition policy for detached worktrees."""

from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class Disposition:
    path: str
    head: str
    state: Literal["candidate", "preserve", "keep"]
    preserve: tuple[str, ...] = ()
    reasons: tuple[str, ...] = ()


def classify(
    *,
    path: str,
    head: str,
    now: int,
    grace_seconds: int,
    last_activity: int,
    unprotected: tuple[str, ...],
    reasons: tuple[str, ...],
) -> Disposition:
    """A candidate is an advisory snapshot, never permission to delete."""
    if grace_seconds <= 0:
        raise ValueError("grace period must be positive")
    if now - last_activity < grace_seconds:
        reasons = (*reasons, "grace-period")
    if reasons:
        return Disposition(path, head, "keep", unprotected, reasons)
    if unprotected:
        return Disposition(path, head, "preserve", unprotected)
    return Disposition(path, head, "candidate")
