"""Workflow runs that GitHub refused to start, as one alert per workflow and event.

On 2026-12-02 GitHub began blocking ``pull_request_target`` on public repos by
default. Seven workflows then ended ``startup_failure`` on every pull request for
six days while every other health check said healthy. A startup_failure means no
job ever ran, so the worker-failure alert never sees it.

One read per pass: ``actions/runs?status=startup_failure`` (the status filter
accepts conclusions), limited to runs created inside ``STARTUP_WINDOW``.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from rotisserie.factory_console.github import GitHub, GitHubError, Obj, items, string
from rotisserie.factory_console.service.alerts_model import Alert

# Long enough that a nightly or per-PR workflow is still visible after a coffee break,
# short enough that a fixed policy clears within two hours.
STARTUP_WINDOW = timedelta(minutes=120)
STARTUP_LIMIT = 100
CONCLUSION = "startup_failure"
KIND = "startup-failure"
UNAVAILABLE_KIND = "check-unavailable"
UNAVAILABLE_KEY = "startup-failure:unavailable"
KEY_PREFIX = "startup-failure:"
EXPLANATION = (
    "the error text is visible only on the run page in the web UI (the API exposes just the "
    "conclusion); a startup_failure usually means a workflow file error or a GitHub Actions "
    "policy or platform change"
)


@dataclass
class _Group:
    workflow: str
    event: str
    count: int
    first: datetime
    latest: datetime
    url: str


def _stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def stamp_local(moment: datetime) -> str:
    """Local wall-clock time with the zone, e.g. 'Tue Dec 08, 1:05 PM CST'."""
    return moment.astimezone().strftime("%a %b %d, %I:%M %p %Z").replace(" 0", " ")


def _parse(value: str) -> datetime | None:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def startup_alerts(runs: Sequence[Obj], now: datetime, total: int = 0) -> list[Alert]:
    """One alert per (workflow, event) with startup_failure runs inside the window."""
    since = now - STARTUP_WINDOW
    groups: dict[tuple[str, str], _Group] = {}
    for run in runs:
        created = _parse(string(run, "created_at"))
        if string(run, "conclusion") != CONCLUSION or created is None or created < since:
            continue
        workflow = string(run, "name") or string(run, "path") or "(unnamed workflow)"
        event = string(run, "event") or "unknown"
        url = string(run, "html_url")
        entry = groups.get((workflow, event))
        if entry is None:
            groups[(workflow, event)] = _Group(workflow, event, 1, created, created, url)
            continue
        entry.count += 1
        entry.first = min(entry.first, created)
        if created >= entry.latest:
            entry.latest, entry.url = created, url
    minutes = int(STARTUP_WINDOW.total_seconds() // 60)
    cut = (
        f" [read {len(runs)} of {total} runs in the window: counts are lower bounds]"
        if total > len(runs)
        else ""
    )
    ordered = sorted(groups.values(), key=lambda g: (-g.count, g.workflow, g.event))
    return [
        Alert(
            f"startup-failure:{g.workflow}:{g.event}",
            KIND,
            f"{g.count} startup_failure {'run' if g.count == 1 else 'runs'} of "
            f"{g.workflow} on {g.event} in {minutes}m "
            f"(first {stamp_local(g.first)}, latest {stamp_local(g.latest)}): {g.url}; "
            f"{EXPLANATION}{cut}",
        )
        for g in ordered
    ]


def check(github: GitHub, now: datetime) -> list[Alert]:
    """Startup-failure alerts, or one 'unavailable' alert when the read fails."""
    path = (
        f"actions/runs?status={CONCLUSION}&created=>={_stamp(now - STARTUP_WINDOW)}"
        f"&per_page={STARTUP_LIMIT}"
    )
    try:
        data = github.repo_api(path)
        body = data if isinstance(data, dict) else {}
        runs = items(body.get("workflow_runs"))
        total = body.get("total_count")
    except GitHubError as error:
        text = f"startup_failure check unavailable: {str(error)[:200]}"
        return [Alert(UNAVAILABLE_KEY, UNAVAILABLE_KIND, text)]
    return startup_alerts(runs, now, total if isinstance(total, int) else 0)
