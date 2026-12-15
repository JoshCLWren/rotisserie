"""Repository-wide workflow runs since a moment, as one plain list.

The manual ``gh run list`` chain this replaces (issue #233) answered "what has
been running, and what failed, since T?" across every workflow in a repository.
This is a list view only: it names each run's status or conclusion, event,
branch, head and duration. Why a run's jobs failed is ``baste checks``' job;
nothing here drills into jobs.

Reads go through the ``actions/runs`` endpoint (or one workflow's ``runs``
endpoint) with a server-side ``created>=`` filter, and pagination is bounded by
the caller's explicit limit: at most ``MAX_PAGES`` pages are ever fetched.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import UTC, datetime

from rotisserie.factory_console.github import GitHub, Obj, integer, items, string, timestamp

# Every value GitHub's ``status`` filter on the runs endpoint accepts: workflow
# statuses (queued, in_progress, ...) and conclusions (failure, success, ...).
STATUSES = (
    "completed",
    "action_required",
    "cancelled",
    "failure",
    "neutral",
    "skipped",
    "stale",
    "success",
    "timed_out",
    "startup_failure",
    "in_progress",
    "queued",
    "requested",
    "waiting",
    "pending",
)
MIN_LIMIT = 1
MAX_LIMIT = 100
DEFAULT_LIMIT = 20
MAX_PAGES = 10


@dataclass(frozen=True)
class WorkflowRun:
    id: int
    workflow: str
    workflow_file: str
    title: str
    event: str
    status: str
    conclusion: str  # "" while the run has not completed
    branch: str
    head_sha: str
    created_at: str
    updated_at: str
    url: str
    run_attempt: int
    duration_seconds: int | None  # set only for a completed run

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def moment(value: str) -> datetime | None:
    """Parse one GitHub ISO timestamp, or None when it does not parse."""
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def parse_run(raw: Obj) -> WorkflowRun:
    """One ``workflow_runs`` entry as plain data; missing fields stay empty."""
    created = timestamp(raw, "created_at")
    updated = timestamp(raw, "updated_at")
    workflow_file = string(raw, "path").rsplit("/", 1)[-1]
    duration_seconds = None
    if string(raw, "status") == "completed" and created is not None and updated is not None:
        duration_seconds = max(0, int((updated - created).total_seconds()))
    return WorkflowRun(
        id=integer(raw, "id") or 0,
        workflow=string(raw, "name") or workflow_file,
        workflow_file=workflow_file,
        title=string(raw, "display_title"),
        event=string(raw, "event"),
        status=string(raw, "status"),
        conclusion=string(raw, "conclusion"),
        branch=string(raw, "head_branch"),
        head_sha=string(raw, "head_sha"),
        created_at=string(raw, "created_at"),
        updated_at=string(raw, "updated_at"),
        url=string(raw, "html_url"),
        run_attempt=integer(raw, "run_attempt") or 1,
        duration_seconds=duration_seconds,
    )


def _matches(run: WorkflowRun, status: str | None) -> bool:
    """GitHub's status filter matches the status or the conclusion."""
    return status is None or run.status == status or run.conclusion == status


def _stamp(since: datetime) -> str:
    return since.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def list_runs(
    github: GitHub,
    *,
    since: datetime,
    limit: int = DEFAULT_LIMIT,
    status: str | None = None,
    workflow: str | None = None,
) -> list[WorkflowRun]:
    """The newest runs created at or after ``since``, at most ``limit`` of them.

    ``status`` filters server-side and again here, so a transport that ignores
    the query still cannot leak a run the caller filtered out. Pagination stops
    at ``limit`` kept runs, at a short page, or once a page is older than
    ``since`` (pages are newest first), and never exceeds ``MAX_PAGES`` pages.
    """
    if isinstance(limit, bool) or not MIN_LIMIT <= limit <= MAX_LIMIT:
        raise ValueError(f"--limit must be between {MIN_LIMIT} and {MAX_LIMIT}")
    if status is not None and status not in STATUSES:
        raise ValueError(f"unknown status {status!r}")
    base = f"actions/workflows/{workflow}/runs" if workflow else "actions/runs"
    per_page = min(MAX_LIMIT, limit)
    found: list[WorkflowRun] = []
    seen: set[int] = set()
    page = 1
    while len(found) < limit and page <= MAX_PAGES:
        params = [f"created=%3E%3D{_stamp(since)}", f"per_page={per_page}", f"page={page}"]
        if status is not None:
            params.insert(0, f"status={status}")
        payload = github.repo_api(f"{base}?{'&'.join(params)}")
        rows = [parse_run(raw) for raw in items(payload, "workflow_runs")]
        if not rows:
            break
        for run in rows:
            if run.id in seen:
                continue
            seen.add(run.id)
            created = moment(run.created_at)
            if created is None or created < since or not _matches(run, status):
                continue
            found.append(run)
            if len(found) >= limit:
                break
        if len(rows) < per_page:
            break
        oldest = min(
            (created for run in rows if (created := moment(run.created_at)) is not None),
            default=None,
        )
        if oldest is not None and oldest < since:
            break
        page += 1
    return found[:limit]
