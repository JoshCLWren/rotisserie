"""Leading indicators of collisions and stalls, for ``baste scorecard``.

Success for this factory is collisions that never happened, so the scorecard
tracks early signals instead of delivery volume. This module owns the bounded
GitHub reads and the window; ``scorecard_metrics`` owns each number's method.

One listing of recently updated closed pull requests defines the window's
merged factory PRs. ``DETAIL_LIMIT`` of the newest are read in depth by
``scorecard_detail``; the rest only contribute time to merge. No list is
paginated past one page, and the per-PR reads stop when the operator
credential's REST quota cannot pay for them. Callers render the result;
nothing here writes.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

from rotisserie.factory_console.github import (
    GitHub,
    GitHubError,
    Obj,
    items,
    timestamp,
)
from rotisserie.factory_console.service import limits as api_limits
from rotisserie.factory_console.service.scorecard_detail import (
    DETAIL_LIMIT,
    details,
    oldest_open,
)
from rotisserie.factory_console.service.scorecard_detail import (
    factory_pull as factory_pull,
)
from rotisserie.factory_console.service.scorecard_metrics import (
    CrashEvidence as CrashEvidence,
)
from rotisserie.factory_console.service.scorecard_metrics import (
    Metric as Metric,
)
from rotisserie.factory_console.service.scorecard_metrics import (
    approval_metric,
    crash_metric,
    oldest,
    quota_metric,
    repair_metric,
    sync_metric,
    time_to_merge,
)

LIST_LIMIT = 100
DETAIL_READS = 3  # commits, comments, timeline per sampled pull request
QUOTA_RESERVE = 10
MERGED_PATHS = "pulls?state=closed&sort=updated&direction=desc&per_page=100"
OPEN_PULLS = "pulls?state=open&sort=created&direction=asc&per_page=100"
OPEN_ISSUES = "issues?state=open&sort=created&direction=asc&per_page=100"


@dataclass(frozen=True)
class Scorecard:
    window: str
    window_hours: int
    since: datetime
    now: datetime
    merged: int | None
    sampled: int
    metrics: tuple[Metric, ...]
    notes: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "window": self.window,
            "window_hours": self.window_hours,
            "since": self.since.isoformat(),
            "now": self.now.isoformat(),
            "merged_in_window": self.merged,
            "detail_sample": self.sampled,
            "metrics": [metric.to_dict() for metric in self.metrics],
            "notes": list(self.notes),
        }


def _reason(error: Exception) -> str:
    return str(error).strip() or error.__class__.__name__


def _closed_pull_requests(github: GitHub) -> tuple[list[Obj], bool]:
    rows = items(github.repo_api(MERGED_PATHS))
    return rows, len(rows) >= LIST_LIMIT


def _merged(github: GitHub, since: datetime) -> tuple[list[Obj], bool]:
    rows, full = _closed_pull_requests(github)
    merged = [
        row
        for row in rows
        if (at := timestamp(row, "merged_at")) is not None and at >= since and factory_pull(row)
    ]
    merged.sort(key=lambda row: timestamp(row, "merged_at") or since, reverse=True)
    oldest = timestamp(rows[-1], "updated_at") if rows else None
    truncated = full and oldest is not None and oldest >= since
    return merged, truncated


def _affordable(github: GitHub, wanted: int) -> int:
    """How many depth reads the REST budget can pay for; ``wanted`` when unreadable."""
    if wanted <= 0:
        return 0
    try:
        report = api_limits.read(github)
    except GitHubError:
        return wanted
    core = report.resources.get("core")
    if core is None:
        return wanted
    return max(0, min(wanted, (core.remaining - QUOTA_RESERVE) // DETAIL_READS))


def _oldest_open(
    github: GitHub, path: str, *, now: datetime, kind: str, factory: bool
) -> tuple[Obj | None, bool, str]:
    try:
        rows = items(github.repo_api(path))
    except GitHubError as exc:
        return None, False, _reason(exc)
    for row in rows:
        if kind == "issue" and "pull_request" in row:
            continue
        if factory and not factory_pull(row):
            continue
        return row, False, ""
    return None, len(rows) >= LIST_LIMIT, ""


def read(
    github: GitHub,
    *,
    now: datetime,
    since: datetime,
    window: str,
    crashes: CrashEvidence,
) -> Scorecard:
    """The scorecard for one window. Reads are one listing plus bounded per-PR detail."""
    notes: list[str] = []
    try:
        merged, truncated = _merged(github, since)
    except GitHubError as exc:
        merged, truncated = None, False
        notes.append(f"The merged-PR listing could not be read ({_reason(exc)}).")
    if truncated:
        notes.append(
            "The newest 100 closed PRs were all updated inside the window; some merged PRs "
            "may be missing from the window counts."
        )
    merged_rows = merged or []
    sample = merged_rows[:DETAIL_LIMIT]
    affordable = _affordable(github, len(sample))
    if affordable < len(sample):
        notes.append(
            f"Low GitHub REST quota: read {affordable} of {len(sample)} sampled PRs in depth; "
            "the rest stay out of the sync, approval and collision metrics."
        )
        sample = sample[:affordable]
    sampled_details = details(github, sample)
    sampled = len(sampled_details)
    if merged is not None and len(merged_rows) > sampled:
        notes.append(
            f"Depth metrics sample the newest {sampled} of {len(merged_rows)} merged factory PRs."
        )
    capped = sum(1 for detail in sampled_details if detail.capped)
    if capped:
        notes.append(f"{capped} sampled PR(s) had a truncated label timeline (100 events).")
    failed = [detail for detail in sampled_details if detail.errors]
    if failed:
        notes.append(
            f"Per-PR reads failed for {len(failed)} sampled PR(s) "
            f"(for example {failed[0].errors[0]}); their metrics are unknown, not zero."
        )
    if store_note := crashes.note:
        notes.append(store_note)

    found = oldest_open(github)
    if found is not None:
        open_pull, pull_truncated, pull_error = found.pull, found.pull_truncated, ""
        open_issue, issue_truncated, issue_error = found.issue, found.issue_truncated, ""
    else:
        open_pull, pull_truncated, pull_error = _oldest_open(
            github, OPEN_PULLS, now=now, kind="pull", factory=True
        )
        open_issue, issue_truncated, issue_error = _oldest_open(
            github, OPEN_ISSUES, now=now, kind="issue", factory=False
        )
    if pull_error:
        notes.append(f"The open-PR listing could not be read ({pull_error}).")
    if issue_error:
        notes.append(f"The open-issue listing could not be read ({issue_error}).")
    if pull_truncated:
        notes.append("No factory PR was on the first page of 100 oldest open pull requests.")
    if issue_truncated:
        notes.append("No open issue was on the first page of 100 oldest open issues.")

    metrics = (
        time_to_merge(merged, window),
        oldest(
            "oldest_open_pull",
            "Oldest open PR",
            open_pull,
            now=now,
            kind="pull",
            truncated=pull_truncated,
            error=pull_error,
        ),
        oldest(
            "oldest_open_issue",
            "Oldest open issue",
            open_issue,
            now=now,
            kind="issue",
            truncated=issue_truncated,
            error=issue_error,
        ),
        sync_metric(sampled_details, window),
        approval_metric(sampled_details, window),
        repair_metric(sampled_details, window),
        crash_metric(crashes, window),
        quota_metric(),
    )
    hours = max(1, round((now - since).total_seconds() / 3600))
    return Scorecard(
        window=window,
        window_hours=hours,
        since=since.astimezone(UTC),
        now=now.astimezone(UTC),
        merged=None if merged is None else len(merged),
        sampled=sampled,
        metrics=metrics,
        notes=tuple(notes),
    )
