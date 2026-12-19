"""Metric rows and their honest methods, for ``baste scorecard``.

A metric is a value, the window it covers, the method (or clearly labeled
proxy) that produced it, and whether the data was known. An unreadable number
is ``unknown``; it is never rendered as zero. Rendering helpers stay here so
the command and both control rooms show the same table.
"""

from __future__ import annotations

import math
import statistics
from dataclasses import asdict, dataclass
from datetime import datetime

from rotisserie.factory_console import runtime
from rotisserie.factory_console.github import Obj, integer, label_names, string, timestamp
from rotisserie.factory_console.service import crashes as crash_service
from rotisserie.factory_console.service.scorecard_detail import DETAIL_LIMIT, Detail

PULL_TEXT = "oldest-first read (GraphQL, REST fallback)"

BRIEFS = {
    "time_to_merge": "created→merged, one closed-PR listing",
    "oldest_open_pull": "oldest factory PR, one oldest-first read",
    "oldest_open_issue": "oldest non-PR issue, one oldest-first read",
    "sync_rounds": "merge commits on each sampled head",
    "approval_invalidations": "approval head vs later syncs (proxy)",
    "collision_repairs": "factory:merge-conflict entries (proxy)",
    "crashes": "existing crash groups by fingerprint",
    "quota_exhaustion": "no explicit state yet",
}


@dataclass(frozen=True)
class CrashEvidence:
    """Crash groups the caller read, already narrowed to the window."""

    groups: tuple[dict[str, object], ...] | None
    source: str
    note: str = ""

    @property
    def known(self) -> bool:
        return self.groups is not None


@dataclass(frozen=True)
class Metric:
    key: str
    label: str
    value: str
    window: str
    method: str
    known: bool
    data: dict[str, object]

    @property
    def brief(self) -> str:
        return BRIEFS.get(self.key, self.method)

    def to_dict(self) -> dict[str, object]:
        return {**asdict(self), "brief": self.brief}


def _hours(seconds: float) -> str:
    """A compact span: 45m, 18h, 1d 6h."""
    seconds = max(0.0, seconds)
    if seconds < 3600:
        return f"{int(seconds // 60)}m"
    hours = seconds / 3600
    if hours < 48:
        return f"{hours:.1f}h"
    return f"{hours / 24:.1f}d"


def percentile(values: list[float], fraction: float) -> float | None:
    """The nearest-rank percentile: the ceil(fraction*n)-th smallest value."""
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, math.ceil(fraction * len(ordered)) - 1)
    return ordered[min(index, len(ordered) - 1)]


def _stage(labels: set[str]) -> str:
    found = runtime.module("factory_work_policy").stage_of(labels)
    return str(found) if found else "no stage label"


def _unknown(
    key: str,
    label: str,
    window: str,
    method: str,
    reason: str,
    *,
    data: dict[str, object] | None = None,
) -> Metric:
    return Metric(
        key=key,
        label=label,
        value=f"unknown ({reason})",
        window=window,
        method=method,
        known=False,
        data={"reason": reason, **(data or {})},
    )


def time_to_merge(merged: list[Obj] | None, window: str) -> Metric:
    label = "Time to merge (median / p90)"
    method = (
        "created_at to merged_at for every window-merged factory PR; nearest-rank p90; "
        "one closed-PR listing"
    )
    if merged is None:
        return _unknown("time_to_merge", label, window, method, "the merged list could not be read")
    spans = [
        (merged_at - created_at).total_seconds() / 3600
        for row in merged
        if (created_at := timestamp(row, "created_at")) is not None
        and (merged_at := timestamp(row, "merged_at")) is not None
    ]
    if not spans:
        return _unknown(
            "time_to_merge", label, window, method, "no factory PR merged in this window"
        )
    median = statistics.median(spans)
    p90 = percentile(spans, 0.9) or median
    return Metric(
        key="time_to_merge",
        label=label,
        value=f"{_hours(median * 3600)} / {_hours(p90 * 3600)}",
        window=window,
        method=method,
        known=True,
        data={"count": len(spans), "median_hours": round(median, 2), "p90_hours": round(p90, 2)},
    )


def oldest(
    key: str,
    label: str,
    row: Obj | None,
    *,
    now: datetime,
    kind: str,
    truncated: bool,
    error: str,
) -> Metric:
    method = f"{PULL_TEXT}, first {kind} the factory owns; its factory stage label"
    if error:
        return _unknown(key, label, "now", method, error)
    if row is None:
        note = "no factory item matched on the first page" if truncated else ""
        value = f"none open ({note})" if note else "none open"
        return Metric(key, label, value, "now", method, True, {"open": 0, "truncated": truncated})
    created = timestamp(row, "created_at")
    age = (now - created).total_seconds() if created is not None else None
    number = integer(row, "number") or 0
    stage = _stage(label_names(row))
    shown = (
        f"#{number} · {_hours(age)} · {stage}" if age is not None else f"#{number} · age unknown"
    )
    return Metric(
        key=key,
        label=label,
        value=shown,
        window="now",
        method=method,
        known=True,
        data={
            "number": number,
            "title": string(row, "title"),
            "age_hours": round(age / 3600, 1) if age is not None else None,
            "stage": stage,
            "url": string(row, "html_url"),
        },
    )


def sync_metric(details: list[Detail], window: str) -> Metric:
    label = "Re-merge rounds per PR (median / worst)"
    method = (
        "merge commits on each sampled PR's final head (two or more parents, message starts "
        "'Merge '); a factory branch only merges its base; "
        f"newest {DETAIL_LIMIT} merged PRs"
    )
    known = [detail for detail in details if detail.syncs is not None]
    if not known:
        return _unknown(
            "sync_rounds", label, window, method, "no sampled PR's commits could be read"
        )
    values = [float(detail.syncs or 0) for detail in known]
    worst = max(known, key=lambda detail: detail.syncs or 0)
    median = statistics.median(values)
    value = f"{median:.1f} / {worst.syncs} (#{worst.number} {worst.title[:40]})"
    return Metric(
        key="sync_rounds",
        label=label,
        value=value,
        window=window,
        method=method,
        known=True,
        data={
            "sampled": len(known),
            "unknown": len(details) - len(known),
            "median": median,
            "worst": worst.syncs,
            "worst_pr": worst.number,
            "worst_title": worst.title,
            "total": int(sum(values)),
        },
    )


def approval_metric(details: list[Detail], window: str) -> Metric:
    label = "Approvals invalidated by a no-op sync"
    method = (
        "trusted markers approving the current commit; a PR counts when an approved head is an "
        "ancestor and every commit after it is a main-sync merge (proxy: the sync may still "
        "carry a fix from main)"
    )
    approvals = sum(len(detail.approvals or ()) for detail in details)
    invalidated = [detail.number for detail in details if detail.invalidated is True]
    unknown = sum(1 for detail in details if detail.invalidated is None)
    if not details:
        return _unknown("approval_invalidations", label, window, method, "nothing was sampled")
    if unknown == len(details) and approvals == 0:
        return _unknown(
            "approval_invalidations", label, window, method, "no approval or commit data was read"
        )
    value = f"{len(invalidated)} PR(s)"
    if unknown:
        value += f" · {unknown} unknown"
    return Metric(
        key="approval_invalidations",
        label=label,
        value=value,
        window=window,
        method=method,
        known=True,
        data={
            "sampled": len(details),
            "approvals": approvals,
            "prs": invalidated,
            "unknown": unknown,
        },
    )


def repair_metric(details: list[Detail], window: str) -> Metric:
    label = "Collision repairs per merged change"
    method = (
        "entries onto the factory:merge-conflict label in each sampled PR's timeline; proxy "
        "for a conflict or shared-file drift repair, not proof the repair succeeded"
    )
    known = [detail for detail in details if detail.conflict_repairs is not None]
    if not known:
        return _unknown("collision_repairs", label, window, method, "no label timeline was read")
    total = sum(detail.conflict_repairs or 0 for detail in known)
    worst = max(known, key=lambda detail: detail.conflict_repairs or 0)
    rate = total / len(known)
    return Metric(
        key="collision_repairs",
        label=label,
        value=(
            f"{rate:.2f} per PR · {total} round(s) · "
            f"worst {worst.conflict_repairs} (#{worst.number})"
        ),
        window=window,
        method=method,
        known=True,
        data={
            "sampled": len(known),
            "unknown": len(details) - len(known),
            "total": total,
            "per_pr": round(rate, 2),
            "worst": worst.conflict_repairs,
            "worst_pr": worst.number,
            "capped": any(detail.capped for detail in known),
        },
    )


def _dispatcher(group: dict[str, object]) -> bool:
    raw = group.get("workflows")
    names = raw if isinstance(raw, list) else [group.get("workflow")]
    return any(isinstance(name, str) and name in crash_service.KEY_WORKFLOWS for name in names)


def _count(group: dict[str, object]) -> int:
    value = group.get("count")
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def crash_metric(evidence: CrashEvidence, window: str) -> Metric:
    label = "Dispatcher crashes (fingerprints / occurrences)"
    method = (
        "the existing crash groups recounted over the window and grouped by fingerprint; "
        "dispatcher groups lead, other factory scripts are counted in the total"
    )
    if not evidence.known:
        return _unknown(
            "crashes", label, window, method, evidence.note or "crashes are unavailable"
        )
    groups = list(evidence.groups or ())
    total = sum(_count(group) for group in groups)
    dispatch = [group for group in groups if _dispatcher(group)]
    dispatch_crashes = sum(_count(group) for group in dispatch)
    return Metric(
        key="crashes",
        label=label,
        value=(
            f"{len(dispatch)} dispatcher groups / {dispatch_crashes} crashes · "
            f"{len(groups)} groups / {total} crashes total"
        ),
        window=window,
        method=method,
        known=True,
        data={
            "source": evidence.source,
            "groups": len(groups),
            "crashes": total,
            "dispatcher_groups": len(dispatch),
            "dispatcher_crashes": dispatch_crashes,
            "fingerprints": [
                {
                    "fingerprint": group.get("fingerprint"),
                    "exception_type": group.get("exception_type"),
                    "script": group.get("script"),
                    "line": group.get("line"),
                    "count": group.get("count"),
                }
                for group in groups[:10]
            ],
        },
    )


def quota_metric() -> Metric:
    return Metric(
        key="quota_exhaustion",
        label="Quota exhaustion events",
        value="unknown (not yet instrumented)",
        window="not instrumented",
        method=(
            "the rate-limit lane has not landed an explicit quota-exhaustion state; "
            "counting throttles would be a guess"
        ),
        known=False,
        data={"reason": "no explicit quota-exhaustion state exists yet"},
    )
