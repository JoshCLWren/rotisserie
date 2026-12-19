#!/usr/bin/env python3
"""Is one work item looping? The shared rule behind the console and the factory's breaker.

An item loops when it has at least ``RUNS`` finished worker runs inside the
window and at least half of them changed nothing (a failure, or no work done),
while it is still open and short of ``factory:ready``. A run that never reached
a model, or failed for a factory, provider or model-catalog reason (control
plane, runner environment, quota, throttle, a provider crash, an unclassified
exit), does not count: it says nothing about the item. Neither does a review run
whose reviewer produced no verdict (``infra_review_failure``: a dead review agent,
a timeout, a missing verdict record): that is the reviewer's failure, not the PR's.
Those runs are bounded separately: ``INFRA_BACKSTOP_RUNS`` of them on one head
inside a day loop the item anyway, so a head that no reviewer can ever finish
is still parked, only later than a head whose code is what keeps failing.
A run that delivered work (pushed repairs or opened the PR) counts as progress
even when its agent then hit the deadline.
Runs before the item's last park do not count, so an owner's retry starts fresh.
Neither does a run that names another head: a push invalidates its evidence.

``baste turning``, ``baste recap``, ``baste doctor``, both control rooms, the
dispatcher's cooling and the self-heal sweep all call ``find``. Pure: callers
bring the runs; nothing here reads the network or the store.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta

RUNS = 4
# Infrastructure review failures on one head that park the item despite not
# counting toward RUNS, read over their own window. The current-commit cooling hold only
# begins after 12 such failures (3 x its limit of 4) and then spaces retries to
# about one an hour, so the breaker's 6h window can never see 12 of them. The
# backstop therefore looks across the cooling reset window (24h,
# FACTORY_NO_DIFF_RETRY_RESET_SECONDS' default) and needs 20: more than cooling's
# budget, so a head cooling is still rotating models onto is not parked, yet a head
# that keeps failing at the cooled cadence is parked within a day. Only this read is
# wider; the RUNS/WINDOW assessment of every other run is unchanged.
INFRA_BACKSTOP_RUNS = 20
INFRA_BACKSTOP_WINDOW_SECONDS = 24 * 3600
WINDOW_SECONDS = 6 * 3600
RUNS_SETTING = "FACTORY_LOOP_RUNS"
WINDOW_SETTING = "FACTORY_LOOP_WINDOW_SECONDS"
UNCOUNTED = frozenset(
    {
        "no_capacity",
        "control_plane_failure",
        "environment_failure",
        "worker_environment_failure",
        "provider_quota",
        "provider_throttle",
        "provider_failure",
        "unknown_failure",
        "model_unavailable",
        "model_retired_410",
    }
)
PRODUCTIVE = frozenset({"success"})
READY = "factory:ready"
BYPASS_LABELS = frozenset({"factory:override", "factory:claimed"})
PARK_KIND = "loop-parked"
RELEASE_KIND = "loop-released"


@dataclass(frozen=True)
class Run:
    at: datetime
    kind: str
    model: str
    outcome: str
    url: str = ""
    delivered: bool = False
    infra_review_failure: bool = False
    head: str = ""

    @property
    def wasted(self) -> bool:
        return not self.delivered and self.outcome not in PRODUCTIVE

    @property
    def counted(self) -> bool:
        if self.delivered:
            return True
        return self.outcome not in UNCOUNTED and not self.infra_review_failure

    def to_dict(self) -> dict[str, object]:
        return {
            "at": self.at.isoformat(),
            "kind": self.kind,
            "model": self.model,
            "outcome": self.outcome,
            "url": self.url,
            "delivered": self.delivered,
            "infra_review_failure": self.infra_review_failure,
            "head": self.head,
        }


@dataclass(frozen=True)
class Loop:
    target: str
    runs: tuple[Run, ...]
    wasted: int
    reason: str
    reason_count: int
    window_seconds: int

    @property
    def number(self) -> int:
        return int(self.target.partition(":")[2])

    def text(self) -> str:
        hours = self.window_seconds // 3600
        return (
            f"{self.wasted} of {len(self.runs)} worker runs in the last {hours}h changed "
            f"nothing; most often {self.reason} ({self.reason_count})."
        )

    def next_step(self) -> str:
        return (
            "The factory asks Jev for one bounded disposition and acts now. To keep it,"
            f" reopen it or force one more try with `baste run --target {self.target}`."
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "target": self.target,
            "text": self.text(),
            "next": self.next_step(),
            "wasted": self.wasted,
            "count": len(self.runs),
            "reason": self.reason,
            "runs": [run.to_dict() for run in self.runs],
        }


def evidence_seconds(window_seconds: int) -> int:
    """How far back a caller must read runs: the widest window any rule here uses."""
    return max(window_seconds, INFRA_BACKSTOP_WINDOW_SECONDS)


def on_head(run: Run, current_head: str) -> bool:
    """A run that names its head is evidence about that head only.

    A push invalidates the evidence recorded before it, so a moved head starts
    its own count instead of inheriting the failures of the head it replaced.
    Runs that name no head (repairs, CI work) carry no such claim.
    """
    return not current_head or not run.head or run.head == current_head


def limits() -> tuple[int, int]:
    """(runs, window seconds): environment overrides, else the defaults."""
    try:
        from factory_settings import integer
    except ImportError:
        return RUNS, WINDOW_SECONDS
    return integer(RUNS_SETTING, RUNS), integer(WINDOW_SETTING, WINDOW_SECONDS)


def bypassed(labels: Collection[str]) -> bool:
    """An owner override or an explicit claim always wins over the breaker."""
    return bool(BYPASS_LABELS & set(labels))


def _infra_backstop(
    target: str, runs: Iterable[Run], now: datetime, since: datetime | None, current_head: str
) -> Loop | None:
    """Count infrastructure failures only for the currently observed PR head."""
    if not current_head:
        return None
    start = now - timedelta(seconds=INFRA_BACKSTOP_WINDOW_SECONDS)
    if since is not None and since > start:
        start = since
    infra = [
        run
        for run in runs
        if start < run.at <= now
        and run.infra_review_failure
        and not run.delivered
        and run.head == current_head
    ]
    if len(infra) < INFRA_BACKSTOP_RUNS:
        return None
    same = tuple(sorted(infra, key=lambda run: run.at))
    reason, count = Counter(run.outcome for run in same).most_common(1)[0]
    return Loop(target, same, len(same), reason, count, INFRA_BACKSTOP_WINDOW_SECONDS)


def assess(
    target: str,
    runs: Iterable[Run],
    *,
    now: datetime,
    threshold: int = RUNS,
    window_seconds: int = WINDOW_SECONDS,
    since: datetime | None = None,
    current_head: str = "",
) -> Loop | None:
    runs = tuple(runs)
    start = now - timedelta(seconds=window_seconds)
    if since is not None and since > start:
        start = since
    counted = tuple(
        sorted(
            (
                run
                for run in runs
                if start < run.at <= now and run.counted and on_head(run, current_head)
            ),
            key=lambda run: run.at,
        )
    )
    wasted = [run for run in counted if run.wasted]
    if len(counted) >= max(threshold, 1) and 2 * len(wasted) >= len(counted):
        reason, count = Counter(run.outcome for run in wasted).most_common(1)[0]
        return Loop(target, counted, len(wasted), reason, count, window_seconds)
    return _infra_backstop(target, runs, now, since, current_head)


def find(
    runs: Mapping[str, Iterable[Run]],
    *,
    now: datetime,
    open_items: Mapping[str, Collection[str]],
    parked_at: Mapping[str, datetime] | None = None,
    current_heads: Mapping[str, str] | None = None,
    threshold: int = RUNS,
    window_seconds: int = WINDOW_SECONDS,
) -> list[Loop]:
    """Loops among open items; ``open_items`` maps each open target to its labels."""
    found: list[Loop] = []
    for target, rows in runs.items():
        labels = open_items.get(target)
        if labels is None or READY in labels:
            continue
        loop = assess(
            target,
            rows,
            now=now,
            threshold=threshold,
            window_seconds=window_seconds,
            since=(parked_at or {}).get(target),
            current_head=(current_heads or {}).get(target, ""),
        )
        if loop is not None:
            found.append(loop)
    return sorted(found, key=lambda loop: (-loop.wasted, loop.target))
