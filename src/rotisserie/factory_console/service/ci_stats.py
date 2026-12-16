"""CI timing statistics over recent successful workflow runs (read-only).

Methodology mirrors the W4 CI audit so numbers stay comparable: sample the
newest successful first-attempt (``run_attempt == 1``) runs of one workflow,
then per run compute wall/queue/critical-path/residual/runner-minutes, plus a
per-job breakdown ranking job names by median duration (``service.ci_job_stats``).
Sampled-run concurrency is reconstructed over time by
``service.ci_concurrency`` from the same fetched intervals.
Medians and p90s are reported per metric with their sample sizes. Optional
event/head-branch filters narrow the sample first (any-of within a dimension,
intersecting across), so PR-head runs measure separately from push-to-main.

Critical path is a longest-path DP over each job's ``needs`` edges. The
REST jobs payload carries no ``needs`` field (verified against live ci.yml
runs: job objects expose id/name/timestamps/steps only), so edges come
from the workflow file fetched at each run's ``head_sha`` (contents API,
one fetch per distinct ``(workflow, head_sha)``, see
``service.ci_workflow_graph``). A run uses basis ``needs_graph`` only when
that graph parses, every timed job maps to a graph job, and no mapped job
is a reusable-workflow caller (``uses:`` jobs expose only their aggregate
duration in the jobs API, so their internal path cannot be priced — those
runs fall back whole, limitation stated). Every other run uses basis
``longest_single_job``. Aggregates are split by basis
(``critical_path_needs_graph`` / ``critical_path_longest_single_job``)
and every payload carries the prevailing ``critical_path_basis``
(``needs_graph``, ``longest_single_job``, or ``mixed``) so a fallback can
never be misread from text, JSON, or the web UI either. Residuals are
per-run honest under either basis; their aggregate mixes bases and the
text output footnotes that when mixed.

Request bounds: the runs list is paginated at 100 rows for at most
``MAX_RUN_PAGES`` pages, each sampled run costs one jobs call per page
(``MAX_JOB_PAGES`` pages of 100), and workflow-file fetches are capped at
``MAX_WORKFLOW_FILES`` distinct ``(workflow, head_sha)`` pairs. A run whose
jobs cannot be fetched within those bounds is excluded from decomposition
and counted, never fabricated; a workflow file that cannot be fetched or
parsed simply leaves its runs on the fallback basis.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

from rotisserie.factory_console.github import GitHub, Obj, integer, items, string, timestamp
from rotisserie.factory_console.service.ci_concurrency import (
    ConcurrencyHistogram,
    build_concurrency_histogram,
    concurrent_median,
)
from rotisserie.factory_console.service.ci_job_stats import JobTiming, build_job_stats
from rotisserie.factory_console.service.ci_workflow_graph import (
    WorkflowGraph,
    fetch_workflow_graph,
)
from rotisserie.factory_console.service.workflow_runs import WorkflowRun, moment, parse_run

MIN_LIMIT = 1
MAX_LIMIT = 100
DEFAULT_LIMIT = 50
MAX_RUN_PAGES = 10
MAX_JOB_PAGES = 3
# Hard cap on distinct (workflow, head_sha) contents fetches per sample;
# equals MAX_LIMIT, so the cap binds only when runs repeat workflows.
MAX_WORKFLOW_FILES = 100
RUNS_PER_PAGE = 100


@dataclass(frozen=True)
class CiJob:
    """One workflow job with the timestamps timing needs."""

    id: int
    name: str
    started_at: str
    duration_seconds: float | None  # None when either timestamp is missing
    needs: tuple[str, ...]  # raw needs tokens as returned (ids or names)
    queue_wait_seconds: float | None = None  # started_at - created_at; None if either missing

    def to_dict(self) -> dict[str, object]:
        """Plain-data view for JSON output."""
        return {
            "id": self.id,
            "name": self.name,
            "duration_seconds": self.duration_seconds,
            "needs": list(self.needs),
            "queue_wait_seconds": self.queue_wait_seconds,
        }


@dataclass(frozen=True)
class MetricSummary:
    """Median and p90 of one metric over its available sample."""

    median_seconds: float | None
    p90_seconds: float | None
    n: int

    def to_dict(self) -> dict[str, object]:
        """Plain-data view for JSON output."""
        return {
            "median_seconds": self.median_seconds,
            "p90_seconds": self.p90_seconds,
            "n": self.n,
        }


@dataclass(frozen=True)
class CiStats:
    """Timing summary for one workflow's recent successful runs."""

    workflow: str
    limit: int
    sampled: int
    decomposed: int
    excluded_from_decomposition: int
    window_start: str
    window_end: str
    run_ids: tuple[int, ...]
    wall: MetricSummary
    queue: MetricSummary
    critical_path_needs_graph: MetricSummary
    critical_path_longest_single_job: MetricSummary
    residual: MetricSummary
    runner_minutes: MetricSummary
    concurrent_median: float | None
    # "needs_graph" | "longest_single_job" | "mixed" over decomposed runs.
    critical_path_basis: str
    events: tuple[str, ...] = ()
    branches: tuple[str, ...] = ()
    jobs: tuple[JobTiming, ...] = ()
    concurrency: ConcurrencyHistogram | None = None

    def to_dict(self) -> dict[str, object]:
        """Plain-data view; filter keys appear only when a filter was applied."""
        payload: dict[str, object] = {
            "workflow": self.workflow,
            "limit": self.limit,
            "sampled": self.sampled,
            "decomposed": self.decomposed,
            "excluded_from_decomposition": self.excluded_from_decomposition,
            "window_start": self.window_start,
            "window_end": self.window_end,
            "run_ids": list(self.run_ids),
            "wall": self.wall.to_dict(),
            "queue": self.queue.to_dict(),
            "critical_path_needs_graph": self.critical_path_needs_graph.to_dict(),
            "critical_path_longest_single_job": self.critical_path_longest_single_job.to_dict(),
            "critical_path_basis": self.critical_path_basis,
            "residual": self.residual.to_dict(),
            "runner_minutes": {
                "median_minutes": (
                    self.runner_minutes.median_seconds / 60
                    if self.runner_minutes.median_seconds is not None
                    else None
                ),
                "p90_minutes": (
                    self.runner_minutes.p90_seconds / 60
                    if self.runner_minutes.p90_seconds is not None
                    else None
                ),
                "n": self.runner_minutes.n,
            },
            "concurrent_median": self.concurrent_median,
            "jobs": [job.to_dict() for job in self.jobs],
            "concurrency": self.concurrency.to_dict() if self.concurrency else None,
        }
        if self.events:
            payload["events"] = list(self.events)
        if self.branches:
            payload["branches"] = list(self.branches)
        return payload


def percentile(values: list[float], q: float) -> float | None:
    """Linear-interpolation percentile of ``values``; None when empty."""
    if not values:
        return None
    ordered = sorted(values)
    rank = q * (len(ordered) - 1)
    low = int(rank)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (rank - low)


def summarize(values: list[float]) -> MetricSummary:
    """Median + p90 summary for one metric's samples."""
    return MetricSummary(
        median_seconds=percentile(values, 0.5),
        p90_seconds=percentile(values, 0.9),
        n=len(values),
    )


def _needs_tokens(raw: Obj) -> tuple[str, ...]:
    """Normalize a job's ``needs`` payload (ids, names, or objects) to strings."""
    value = raw.get("needs")
    if not isinstance(value, list):
        return ()
    tokens: list[str] = []
    for entry in value:
        if isinstance(entry, bool):
            continue
        if isinstance(entry, (int, str)):
            tokens.append(str(entry))
        elif isinstance(entry, dict):
            ident = entry.get("id", entry.get("name", ""))
            if isinstance(ident, (int, str)) and str(ident):
                tokens.append(str(ident))
    return tuple(tokens)


def parse_job(raw: Obj) -> CiJob:
    """One jobs-API entry as plain data; missing timestamps keep duration None."""
    created = timestamp(raw, "created_at")
    started = timestamp(raw, "started_at")
    completed = timestamp(raw, "completed_at")
    duration_seconds = None
    if started is not None and completed is not None:
        duration_seconds = max(0.0, (completed - started).total_seconds())
    queue_wait_seconds = None
    if created is not None and started is not None:
        queue_wait_seconds = max(0.0, (started - created).total_seconds())
    return CiJob(
        id=integer(raw, "id") or 0,
        name=string(raw, "name"),
        started_at=string(raw, "started_at"),
        duration_seconds=duration_seconds,
        needs=_needs_tokens(raw),
        queue_wait_seconds=queue_wait_seconds,
    )


def critical_path_seconds(jobs: list[CiJob]) -> float:
    """Longest needs-chain duration sum over jobs that have durations.

    Needs tokens resolve by job id first, then by name; unresolved tokens
    and cycles contribute nothing. With no needs data (the current jobs
    API) every job is a root and this is the longest single job.
    """
    timed = [job for job in jobs if job.duration_seconds is not None]
    by_id = {str(job.id): job for job in timed}
    by_name = {job.name: job for job in timed}
    memo: dict[int, float] = {}

    def longest(job: CiJob, visiting: frozenset[int]) -> float:
        if job.id in memo:
            return memo[job.id]
        if job.id in visiting:
            return 0.0
        best = 0.0
        for token in job.needs:
            parent = by_id.get(token) or by_name.get(token)
            if parent is not None and parent.id != job.id:
                best = max(best, longest(parent, visiting | {job.id}))
        memo[job.id] = (job.duration_seconds or 0.0) + best
        return memo[job.id]

    return max((longest(job, frozenset()) for job in timed), default=0.0)


def graph_jobs(timed: list[CiJob], graph: WorkflowGraph | None) -> list[CiJob] | None:
    """Timed jobs re-keyed onto workflow-file job ids, or None to fall back.

    A job maps by API name to a graph job id or its stated display name.
    Fallback (None) when the graph is missing, any timed job is unmapped
    or ambiguously mapped, or any mapped job calls a reusable workflow.
    """
    if graph is None:
        return None
    by_display: dict[str, str] = {}
    for job_id, display in graph.names.items():
        if display in by_display and by_display[display] != job_id:
            return None
        by_display[display] = job_id
    mapped: list[CiJob] = []
    seen: set[str] = set()
    for job in timed:
        graph_id = job.name if job.name in graph.needs else by_display.get(job.name)
        if graph_id is None or graph_id in seen or graph_id in graph.reusable:
            return None
        seen.add(graph_id)
        mapped.append(
            CiJob(
                id=job.id,
                name=graph_id,
                started_at=job.started_at,
                duration_seconds=job.duration_seconds,
                needs=graph.needs.get(graph_id, ()),
                queue_wait_seconds=job.queue_wait_seconds,
            )
        )
    return mapped


def _stamp(since: datetime) -> str:
    """GitHub ``created>=`` stamp for a moment."""
    return since.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_filter(values: tuple[str, ...], label: str) -> tuple[str, ...]:
    """Trim and dedupe one filter dimension, refusing empty values."""
    normalized = tuple(dict.fromkeys(value.strip() for value in values))
    if any(not value for value in normalized):
        raise ValueError(f"--{label} must not be empty")
    return normalized


def sample_runs(
    github: GitHub,
    *,
    workflow: str,
    limit: int,
    since: datetime | None,
    events: tuple[str, ...] = (),
    branches: tuple[str, ...] = (),
) -> list[WorkflowRun]:
    """Newest successful first-attempt runs of ``workflow``, at most ``limit``.

    Server-side ``status=success`` plus client-side rechecks (conclusion,
    attempt, window, event/branch filters), newest first, at most
    ``MAX_RUN_PAGES`` pages of 100; filtered-out runs skip ``limit``.
    """
    if isinstance(limit, bool) or not MIN_LIMIT <= limit <= MAX_LIMIT:
        raise ValueError(f"--limit must be between {MIN_LIMIT} and {MAX_LIMIT}")
    event_filter = _normalize_filter(events, "event")
    branch_filter = _normalize_filter(branches, "branch")
    found: list[WorkflowRun] = []
    seen: set[int] = set()
    page = 1
    while len(found) < limit and page <= MAX_RUN_PAGES:
        params = ["status=success", f"per_page={RUNS_PER_PAGE}", f"page={page}"]
        if since is not None:
            params.insert(1, f"created=%3E%3D{_stamp(since)}")
        payload = github.repo_api(f"actions/workflows/{workflow}/runs?{'&'.join(params)}")
        rows = [parse_run(raw) for raw in items(payload, "workflow_runs")]
        if not rows:
            break
        for run in rows:
            if run.id in seen:
                continue
            seen.add(run.id)
            if run.status != "completed" or run.conclusion != "success" or run.run_attempt != 1:
                continue
            if event_filter and run.event not in event_filter:
                continue
            if branch_filter and run.branch not in branch_filter:
                continue
            created = moment(run.created_at)
            if since is not None and (created is None or created < since):
                continue
            found.append(run)
            if len(found) >= limit:
                break
        if len(rows) < RUNS_PER_PAGE:
            break
        if since is not None:
            oldest = min(
                (created for run in rows if (created := moment(run.created_at)) is not None),
                default=None,
            )
            if oldest is not None and oldest < since:
                break
        page += 1
    return found[:limit]


def fetch_jobs(github: GitHub, run_id: int) -> list[CiJob] | None:
    """All jobs of one run, or None when they exceed the bounded page cap."""
    jobs: list[CiJob] = []
    page = 1
    while page <= MAX_JOB_PAGES:
        payload = github.repo_api(
            f"actions/runs/{run_id}/jobs?per_page={RUNS_PER_PAGE}&page={page}"
        )
        rows = [parse_job(raw) for raw in items(payload, "jobs")]
        jobs.extend(rows)
        total_value = payload.get("total_count") if isinstance(payload, dict) else None
        total = (
            total_value
            if isinstance(total_value, int) and not isinstance(total_value, bool)
            else None
        )
        if total is not None and len(jobs) >= total:
            return jobs
        if len(rows) < RUNS_PER_PAGE:
            return jobs
        page += 1
    return None


def compute_stats(
    github: GitHub,
    *,
    workflow: str = "ci.yml",
    limit: int = DEFAULT_LIMIT,
    since: datetime | None = None,
    events: tuple[str, ...] = (),
    branches: tuple[str, ...] = (),
) -> CiStats:
    """Timing statistics for the newest successful first-attempt runs.

    ``events``/``branches`` filter the sample before any figure is
    computed, so every reported metric describes only matching runs.
    Runs whose jobs are missing, unfetchable within the page cap, or all
    timestamp-less are excluded from decomposition and counted in
    ``excluded_from_decomposition``; wall time still uses every sampled run.
    """
    event_filter = _normalize_filter(events, "event")
    branch_filter = _normalize_filter(branches, "branch")
    runs = sample_runs(
        github,
        workflow=workflow,
        limit=limit,
        since=since,
        events=event_filter,
        branches=branch_filter,
    )
    walls: list[float] = []
    queues: list[float] = []
    criticals_graph: list[float] = []
    criticals_fallback: list[float] = []
    residuals: list[float] = []
    runner_seconds: list[float] = []
    job_samples: list[tuple[int, tuple[CiJob, ...]]] = []
    excluded = 0
    graphs: dict[tuple[str, str], WorkflowGraph | None] = {}
    for run in runs:
        wall = run.duration_seconds
        if wall is None:
            continue
        walls.append(float(wall))
        jobs = fetch_jobs(github, run.id)
        timed = [job for job in jobs if job.duration_seconds is not None] if jobs else []
        created = moment(run.created_at)
        starts: list[datetime] = []
        for job in timed:
            started = moment(job.started_at)
            if started is not None:
                starts.append(started)
        if not timed or created is None or not starts:
            excluded += 1
            continue
        queue = max(0.0, (min(starts) - created).total_seconds())
        key = (workflow, run.head_sha)
        if key not in graphs:
            graphs[key] = (
                fetch_workflow_graph(github, workflow, run.head_sha)
                if run.head_sha and len(graphs) < MAX_WORKFLOW_FILES
                else None
            )
        mapped = graph_jobs(timed, graphs[key])
        if mapped is not None:
            critical = critical_path_seconds(mapped)
            criticals_graph.append(critical)
        else:
            critical = critical_path_seconds(timed)
            if any(job.needs for job in timed):
                # Jobs-API needs (possible future payloads) still price the DAG.
                criticals_graph.append(critical)
            else:
                criticals_fallback.append(critical)
        queues.append(queue)
        job_samples.append((run.id, tuple(timed)))
        residuals.append(max(0.0, float(wall) - queue - critical))
        runner_seconds.append(sum(job.duration_seconds or 0.0 for job in timed))
    created_values = [run.created_at for run in runs]
    return CiStats(
        workflow=workflow,
        limit=limit,
        sampled=len(runs),
        decomposed=len(queues),
        excluded_from_decomposition=excluded,
        window_start=min(created_values) if created_values else "",
        window_end=max(created_values) if created_values else "",
        run_ids=tuple(run.id for run in runs),
        wall=summarize(walls),
        queue=summarize(queues),
        critical_path_needs_graph=summarize(criticals_graph),
        critical_path_longest_single_job=summarize(criticals_fallback),
        residual=summarize(residuals),
        runner_minutes=summarize(runner_seconds),
        concurrent_median=concurrent_median(runs),
        critical_path_basis=(
            "mixed"
            if criticals_graph and criticals_fallback
            else "needs_graph"
            if criticals_graph
            else "longest_single_job"
        ),
        events=event_filter,
        branches=branch_filter,
        jobs=build_job_stats(job_samples, decomposed=len(queues)),
        concurrency=build_concurrency_histogram(runs),
    )
