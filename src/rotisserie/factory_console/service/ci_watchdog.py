"""Detect reviewed PRs with missing/stalled CI and ghost queued CI runs.

A reviewed PR that lost its ``CI Summary`` (cancelled, missing, failed, or
stuck pending) deadlocks merge because the factory waits for the required
check. This module classifies that state from plain GitHub data and offers a
safe retrigger for missing/cancelled CI (dispatch ``ci.yml`` on the PR's head
branch). It never bypasses gates, never closes PRs, and never touches PRs that
are not in the reviewed/review-ready set.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime

from rotisserie.factory_console.github import (
    GitHub,
    Obj,
    integer,
    items,
    label_names,
    obj,
    string,
    timestamp,
)
from rotisserie.factory_console.service import checks as check_runs
from rotisserie.factory_console.service import workflow_runs

CI_WORKFLOW = "ci.yml"
CI_SUMMARY = "CI Summary"
DEFAULT_STALLED_MINUTES = 30
DEFAULT_GHOST_MINUTES = 30

# PRs considered "reviewed/review-ready" for this watchdog.
REVIEW_STAGE = "factory:review"
UNOWNED = "factory:unowned"
BUILDING = "factory:building"
CHANGES_REQUESTED = "factory:changes-requested"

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


def is_review_watch_candidate(labels: Sequence[str], *, draft: bool) -> bool:
    """True for open reviewed/review-ready PRs this watchdog should inspect.

    Selected: carries ``factory:review`` (review stage), including the normal
    unowned review-ready form (``factory:review`` + ``factory:unowned``).
    Excluded: drafts and PRs explicitly building or changes-requested, which are
    owned by another stage and must not be retriggered by this watchdog.
    """
    names = set(labels)
    if draft:
        return False
    if REVIEW_STAGE not in names:
        return False
    if names & {BUILDING, CHANGES_REQUESTED}:
        return False
    return True


def _age_seconds(raw: str, now: datetime) -> int | None:
    moment = workflow_runs.moment(raw)
    if moment is None:
        return None
    return max(0, int((now - moment).total_seconds()))


def classify_ci_summary(
    runs: Sequence[Obj],
    *,
    now: datetime,
    stalled_after_seconds: int,
    check_name: str = CI_SUMMARY,
) -> tuple[str, str, str, str, int | None]:
    """(problem, status, conclusion, url, age_seconds) for ``check_name`` at a head.

    Returns ``("", status, conclusion, url, age_seconds)`` when the check is
    healthy/passing or merely pending but not stalled. ``problem`` is one of
    ``missing|cancelled|failed|stalled|unknown`` when action is needed.
    """
    latest: Obj | None = None
    for run in check_runs._latest_by_name(list(runs)):
        if string(run, "name") == check_name:
            latest = run
            break
    if latest is None:
        return PROBLEM_MISSING, "", "", "", None

    status = string(latest, "status").lower()
    conclusion = string(latest, "conclusion").lower()
    url = string(latest, "html_url")
    # Age for stalled detection: prefer started_at, then created_at.
    started = string(latest, "started_at") or string(latest, "created_at")
    age = _age_seconds(started, now) if started else None

    if status in check_runs.PENDING_STATUSES:
        if age is not None and age >= stalled_after_seconds:
            return PROBLEM_STALLED, status, conclusion, url, age
        return "", status, conclusion, url, age

    if status != "completed":
        # Unknown non-terminal status: treat as stalled only when old enough.
        if age is not None and age >= stalled_after_seconds:
            return PROBLEM_STALLED, status, conclusion, url, age
        return "", status, conclusion, url, age

    if conclusion == "cancelled":
        return PROBLEM_CANCELLED, status, conclusion, url, age
    if conclusion in check_runs.FAILED:
        return PROBLEM_FAILED, status, conclusion, url, age
    if conclusion == "success":
        return "", status, conclusion, url, age
    # Any other completed non-success conclusion is treated as failed.
    return PROBLEM_FAILED, status, conclusion, url, age


def find_ghost_queued_runs(
    runs: Sequence[workflow_runs.WorkflowRun],
    *,
    now: datetime,
    older_than_seconds: int,
    workflow_file: str = CI_WORKFLOW,
    event: str = "workflow_dispatch",
) -> list[GhostRun]:
    """Queued workflow_dispatch CI runs older than the threshold."""
    found: list[GhostRun] = []
    for run in runs:
        if run.status != "queued":
            continue
        if event and run.event != event:
            continue
        if workflow_file and run.workflow_file != workflow_file:
            continue
        age = _age_seconds(run.created_at, now)
        if age is None or age < older_than_seconds:
            continue
        found.append(
            GhostRun(
                id=run.id,
                workflow=run.workflow,
                workflow_file=run.workflow_file,
                event=run.event,
                status=run.status,
                conclusion=run.conclusion,
                branch=run.branch,
                head_sha=run.head_sha,
                created_at=run.created_at,
                url=run.url,
                age_seconds=age,
            )
        )
    found.sort(key=lambda row: (row.age_seconds, row.id), reverse=True)
    return found


def _pull_from_raw(raw: Obj) -> WatchedPR:
    head = obj(raw.get("head"))
    return WatchedPR(
        number=integer(raw, "number") or 0,
        title=string(raw, "title"),
        url=string(raw, "html_url"),
        head_sha=string(head, "sha"),
        head_branch=string(head, "ref"),
        draft=bool(raw.get("draft")),
        labels=tuple(label_names(raw)),
    )


def list_open_pulls(github: GitHub) -> list[WatchedPR]:
    """Open PRs (REST), including head branch/ref needed for retrigger."""
    rows: list[WatchedPR] = []
    for page in range(1, 31):
        batch = items(github.repo_api(f"pulls?state=open&per_page=100&page={page}"))
        rows.extend(_pull_from_raw(raw) for raw in batch)
        if len(batch) < 100:
            break
    return rows


def _problem_for_pull(
    pull: WatchedPR,
    *,
    runs: Sequence[Obj],
    now: datetime,
    stalled_after_seconds: int,
) -> CIProblem | None:
    problem, status, conclusion, check_url, age = classify_ci_summary(
        runs, now=now, stalled_after_seconds=stalled_after_seconds
    )
    if not problem:
        return None
    retriggerable = problem in (PROBLEM_MISSING, PROBLEM_CANCELLED)
    action = ""
    if retriggerable:
        action = f"dispatch {CI_WORKFLOW} on {pull.head_branch} for head {pull.head_sha[:8]}"
    elif problem == PROBLEM_FAILED:
        action = "inspect failing CI Summary / checks; assign a repair lane if needed"
    elif problem == PROBLEM_STALLED:
        action = "inspect stalled CI Summary / queued workflow runs before retriggering"
    return CIProblem(
        pr=pull.number,
        title=pull.title,
        url=pull.url,
        head_sha=pull.head_sha,
        head_branch=pull.head_branch,
        problem=problem,
        check_name=CI_SUMMARY,
        check_status=status,
        check_conclusion=conclusion,
        check_url=check_url,
        age_seconds=age,
        retriggerable=retriggerable,
        action=action,
    )


def scan_reviewed_pr_ci(
    github: GitHub,
    *,
    now: datetime,
    stalled_minutes: int = DEFAULT_STALLED_MINUTES,
    ghost_minutes: int = DEFAULT_GHOST_MINUTES,
    pulls: Sequence[WatchedPR] | None = None,
    runs_for_head: dict[str, list[Obj]] | None = None,
    queued_runs: Sequence[workflow_runs.WorkflowRun] | None = None,
) -> WatchdogReport:
    """Scan reviewed/review-ready PRs for CI Summary problems and ghost queued runs.

    ``pulls``, ``runs_for_head`` and ``queued_runs`` are injectable for tests;
    when omitted they are read from GitHub.
    """
    stalled_after_seconds = max(0, stalled_minutes) * 60
    ghost_after_seconds = max(0, ghost_minutes) * 60
    source = list(pulls) if pulls is not None else list_open_pulls(github)
    candidates = [pull for pull in source if is_review_watch_candidate(pull.labels, draft=pull.draft)]

    problems: list[CIProblem] = []
    for pull in sorted(candidates, key=lambda row: row.number):
        try:
            if runs_for_head is not None:
                runs = runs_for_head.get(pull.head_sha.lower(), [])
            else:
                runs = check_runs.latest_runs(github, pull.head_sha) if pull.head_sha else []
        except Exception:
            # noqa: BLE001 - one unread PR must not block the scan
            # Surface as unknown problem, not missing/retriggerable.
            problems.append(
                CIProblem(
                    pr=pull.number,
                    title=pull.title,
                    url=pull.url,
                    head_sha=pull.head_sha,
                    head_branch=pull.head_branch,
                    problem=PROBLEM_UNKNOWN,
                    check_name=CI_SUMMARY,
                    check_status="",
                    check_conclusion="",
                    check_url="",
                    retriggerable=False,
                    action="inspect CI Summary read failure; do not retrigger",
                )
            )
            continue
        problem = _problem_for_pull(
            pull,
            runs=runs,
            now=now,
            stalled_after_seconds=stalled_after_seconds,
        )
        if problem is not None:
            problems.append(problem)

    if queued_runs is None:
        try:
            queued_runs = _list_queued_ci_runs(github)
        except Exception:  # noqa: BLE001 - ghost-run listing is best-effort
            queued_runs = []
    ghosts = find_ghost_queued_runs(
        queued_runs,
        now=now,
        older_than_seconds=ghost_after_seconds,
        workflow_file=CI_WORKFLOW,
        event="workflow_dispatch",
    )
    return WatchdogReport(
        prs=tuple(problems),
        ghost_runs=tuple(ghosts),
        scanned_prs=len(candidates),
        stalled_minutes=stalled_minutes,
        ghost_minutes=ghost_minutes,
    )


def _list_queued_ci_runs(github: GitHub) -> list[workflow_runs.WorkflowRun]:
    """Queued CI workflow runs (bounded pages)."""
    found: list[workflow_runs.WorkflowRun] = []
    seen: set[int] = set()
    for page in range(1, 11):
        payload = github.repo_api(
            f"actions/workflows/{CI_WORKFLOW}/runs?status=queued&per_page=100&page={page}"
        )
        rows = [workflow_runs.parse_run(raw) for raw in items(payload, "workflow_runs")]
        if not rows:
            break
        for run in rows:
            if run.id in seen:
                continue
            seen.add(run.id)
            found.append(run)
        if len(rows) < 100:
            break
    return found


def retrigger_ci(
    github: GitHub,
    problems: Sequence[CIProblem],
    *,
    workflow: str = CI_WORKFLOW,
    dry_run: bool = False,
) -> list[RetriggerAction]:
    """Dispatch CI for missing/cancelled PR heads. Safe and explicit.

    Only problems marked retriggerable are acted on. Dispatch uses the PR head
    branch ref (never main) so GitHub runs CI for that branch.
    """
    actions: list[RetriggerAction] = []
    seen: set[tuple[int, str]] = set()
    for row in problems:
        if not row.retriggerable:
            continue
        key = (row.pr, row.head_sha.lower())
        if key in seen:
            continue
        seen.add(key)
        if not row.head_branch:
            actions.append(
                RetriggerAction(
                    pr=row.pr,
                    head_branch=row.head_branch,
                    workflow=workflow,
                    ok=False,
                    text=f"PR #{row.pr}: cannot retrigger, missing head branch",
                )
            )
            continue
        if dry_run:
            actions.append(
                RetriggerAction(
                    pr=row.pr,
                    head_branch=row.head_branch,
                    workflow=workflow,
                    ok=True,
                    text=(
                        f"PR #{row.pr}: would dispatch {workflow} for {row.head_branch} "
                        f"@ {row.head_sha[:8]}"
                    ),
                )
            )
            continue
        try:
            github.repo_api(
                f"actions/workflows/{workflow}/dispatches",
                method="POST",
                fields={"ref": row.head_branch},
            )
        except Exception as exc:  # noqa: BLE001 - report per PR, continue batch
            actions.append(
                RetriggerAction(
                    pr=row.pr,
                    head_branch=row.head_branch,
                    workflow=workflow,
                    ok=False,
                    text=f"PR #{row.pr}: dispatch failed: {exc}",
                )
            )
        else:
            actions.append(
                RetriggerAction(
                    pr=row.pr,
                    head_branch=row.head_branch,
                    workflow=workflow,
                    ok=True,
                    text=(
                        f"PR #{row.pr}: dispatched {workflow} for {row.head_branch} "
                        f"@ {row.head_sha[:8]}"
                    ),
                )
            )
    return actions
