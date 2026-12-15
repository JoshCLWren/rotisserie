"""Failed worker runs, grouped by the job and step where each one failed.

Each row carries the error annotation, the outcome class the persist step
recorded, the provider, the target and a link to the run.
"""

from __future__ import annotations

import re
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any

from rotisserie.factory_console import runtime
from rotisserie.factory_console.github import (
    GitHub,
    GitHubError,
    Obj,
    integer,
    items,
    job_name,
    string,
)
from rotisserie.factory_console.tracker import WORKER_WORKFLOW, Tracker, completed, run_version
from rotisserie.factory_console.verdicts import failure_reasons, outcome_class

WORKER_JOB = "run / factory"
PERSIST_JOB = "Persist trusted worker outcome"
FAILED_CONCLUSIONS = ("failure", "timed_out", "startup_failure")
TITLE_WORKER = re.compile(r"^Factory (\d+) ")
# Ceiling on concurrent GitHub subprocesses while reading candidates.
# Unchanged from the previous candidate pool: `gh` process spawns (and
# the rate-limit budget behind them) are the scarce resource, and the
# annotations/log reads now overlap inside that same bound instead of
# chaining sequentially behind each candidate's jobs read.
FAILURE_WORKERS = 6


@dataclass(frozen=True)
class WorkerFailure:
    run_id: int
    url: str
    finished_at: str
    worker: str
    job: str
    step: str
    error: str
    outcome_class: str
    provider: str
    model: str
    target: str
    selection: str = ""
    kind: str = ""

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass
class FailureGroup:
    job: str
    step: str
    runs: list[WorkerFailure] = field(default_factory=list)

    def errors(self) -> Counter[str]:
        return Counter(run.error or "(no error annotation)" for run in self.runs)

    def classes(self) -> Counter[str]:
        return Counter(run.outcome_class or "unrecorded" for run in self.runs)

    def causes(self) -> Counter[str]:
        """The classes the factory's current rules give these runs."""
        return Counter(real_cause(run) or "unrecorded" for run in self.runs)

    def to_dict(self) -> dict[str, object]:
        return {
            "job": self.job,
            "step": self.step,
            "count": len(self.runs),
            "errors": dict(self.errors().most_common()),
            "classes": dict(self.classes().most_common()),
            "causes": dict(self.causes().most_common()),
            "runs": [run.to_dict() for run in self.runs],
        }


def real_cause(row: WorkerFailure) -> str:
    """The recorded class, or ``no_capacity`` when the factory's capacity rule matches.

    Runs recorded before a capacity exit was recognized carry an older class
    for the same exit, so the error is checked with the factory's own rule.
    """
    if row.outcome_class == "no_capacity" or not row.error:
        return row.outcome_class
    try:
        rule = runtime.module("factory_dynamic_outcome").capacity_reason
    except runtime.RuntimeUnavailableError:
        return row.outcome_class
    return "no_capacity" if rule(row.error) else row.outcome_class


@dataclass(frozen=True)
class FailureTarget:
    """The item a failure run worked on: ``pr:N``, ``issue:N`` or a bare N."""

    kind: str  # "pr", "issue", or "" when the caller gave only a number
    number: int

    def matches(self, recorded: str) -> bool:
        """Whether the run's recorded target names this item, exactly."""
        if self.kind:
            return recorded == f"{self.kind}:{self.number}"
        return recorded in (f"pr:{self.number}", f"issue:{self.number}")


@dataclass(frozen=True)
class RunWindow:
    """Runs listed since a moment, and whether the page bound left older ones out."""

    runs: list[Obj]
    truncated: bool = False


def runs_window(github: GitHub, workflow: str, iso: str, *, pages: int = 3) -> RunWindow:
    """The newest runs created since ``iso``, with a bounded number of pages.

    ``truncated`` means every allowed page was full, so runs older than the
    returned ones may exist inside the same time window. Callers say so
    instead of presenting the sample as the whole window.
    """
    found: list[Obj] = []
    for page in range(1, pages + 1):
        rows = items(
            github.repo_api(
                f"actions/workflows/{workflow}/runs?created=%3E%3D{iso}&per_page=100&page={page}"
            ),
            "workflow_runs",
        )
        found += rows
        if len(rows) < 100:
            return RunWindow(found, False)
    return RunWindow(found, True)


def runs_since(github: GitHub, workflow: str, iso: str, *, pages: int = 3) -> list[Obj]:
    return runs_window(github, workflow, iso, pages=pages).runs


def first_failed_step(jobs: list[Obj]) -> tuple[str, str]:
    """The first failing (job, step), checking the worker job before the others."""
    ordered = sorted(jobs, key=lambda job: job_name(job) != WORKER_JOB)
    for job in ordered:
        for step in items(job, "steps"):
            if string(step, "conclusion") == "failure":
                return job_name(job), string(step, "name")
    for job in ordered:
        if string(job, "conclusion") in FAILED_CONCLUSIONS:
            return job_name(job), ""
    return "", ""


def _job_named(jobs: list[Obj], name: str) -> Obj | None:
    return next((job for job in jobs if job_name(job).startswith(name)), None)


def read_failure(tracker: Tracker, run: Obj) -> WorkerFailure | None:
    run_id = integer(run, "id")
    if run_id is None:
        return None
    try:
        jobs = tracker.jobs(run_id, version=run_version(run))
    except GitHubError:
        return None
    job, step = first_failed_step(jobs)
    failing = _job_named(jobs, job) if job else None
    errors = (
        failure_reasons(tracker.annotations(integer(failing, "id") or 0, final=completed(failing)))
        if failing
        else []
    )
    persist = _job_named(jobs, PERSIST_JOB)
    recorded = (
        outcome_class(tracker.log(integer(persist, "id") or 0, final=completed(persist)))
        if persist
        else {}
    )
    return _assemble_failure(run_id, run, jobs, errors, recorded)


def _assemble_failure(
    run_id: int, run: Obj, jobs: list[Obj], errors: list[str], recorded: dict[str, str]
) -> WorkerFailure:
    """Assemble one row from its already-read jobs, annotations and outcome log."""
    job, step = first_failed_step(jobs)
    title = TITLE_WORKER.match(string(run, "display_title"))
    worker = title.group(1) if title else ""
    source = recorded.get("source", "")
    if source:
        provider = runtime.provider_for_source(source)
    else:
        found = runtime.provider_for_worker(worker) if worker else None
        provider = found.name if found else ""
    return WorkerFailure(
        run_id=run_id,
        url=string(run, "html_url"),
        finished_at=string(run, "updated_at"),
        worker=worker,
        job=job or "unknown job",
        step=step,
        error=errors[0] if errors else "",
        outcome_class=recorded.get("class", ""),
        provider=provider,
        model=recorded.get("model", ""),
        target=recorded.get("target", ""),
        selection=recorded.get("selection", ""),
        kind=recorded.get("kind", ""),
    )


def worker_failures(
    github: GitHub,
    start: datetime,
    *,
    limit: int = 60,
    tracker: Tracker | None = None,
    runs: list[Obj] | None = None,
    target: FailureTarget | None = None,
) -> list[WorkerFailure]:
    """The most recent failed worker runs created since ``start``, newest first.

    ``target`` keeps only runs that worked on that exact item. Filtering reads
    every failed run the window returned (already bounded by ``runs_window``),
    because the target is recorded in each run's persist log, not in the run
    list; ``limit`` then bounds the matches.
    """
    if runs is None:
        iso = start.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        runs = runs_since(github, WORKER_WORKFLOW, iso)
    failed = [run for run in runs if string(run, "conclusion") in FAILED_CONCLUSIONS]
    failed.sort(key=lambda run: string(run, "updated_at"), reverse=True)
    candidates = failed if target is not None else failed[:limit]
    rows = _read_candidates(github, tracker, candidates)
    if target is not None:
        rows = [row for row in rows if target.matches(row.target)]
    return rows[:limit]


def _task_tracker(base: GitHub, tracker: Tracker | None) -> tuple[Tracker, GitHub | None]:
    """A tracker on its own GitHub clone (doctor's per-task discipline).

    Clones carry their own deadline and call count over the shared read
    cache, so one task's bounded block cannot move another's deadline
    and call accounting is summed back onto the base client by the
    caller. Clients without `clone` (test doubles) are shared as-is.
    The second element is the clone whose calls to sum, or None when
    the base client itself was used (its counter already moved).
    """
    clone: GitHub | None = None
    factory = getattr(base, "clone", None)
    if callable(factory):
        try:
            clone = factory()
        except Exception:
            clone = None
    client = clone if clone is not None else base
    # Only a clone with a real call counter contributes to the summed
    # total; the shared base client's counter already moved for it.
    counted = clone if isinstance(getattr(clone, "calls", None), int) else None
    if tracker is not None:
        return Tracker(client, clock=tracker.clock), counted
    return Tracker(client), counted


def _read_candidates(
    github: GitHub, tracker: Tracker | None, candidates: list[Obj]
) -> list[WorkerFailure]:
    """Read every candidate's jobs, annotations and persist log.

    One pool bounded by `FAILURE_WORKERS` runs the whole task graph: a
    candidate's annotations and log reads (independent once its jobs
    are known) are submitted as soon as its jobs read lands, instead of
    chaining behind it on a single worker. Results are keyed by
    candidate index and assembled in candidate order, so output order
    is today's sequential order regardless of completion order. A
    candidate whose GitHub read fails loses only its own row (or just
    its annotations/log detail); unexpected errors propagate exactly
    as they did through the sequential pool.map. The set of fetches is exactly
    the sequential one: one jobs read per candidate, plus one
    annotations and one log read when the matching jobs exist.
    """
    if not candidates:
        return []
    base = tracker.github if tracker is not None else github

    # Fetch tasks isolate GitHub errors to their candidate (the
    # sequential read_failure semantics); anything else propagates, so
    # a programming error in a task or in assembly fails loudly here
    # exactly as it did through the old pool.map instead of silently
    # dropping every row.
    def jobs_task(run_id: int, run: Obj) -> tuple[list[Obj] | None, int]:
        task_tracker, clone = _task_tracker(base, tracker)
        try:
            jobs = task_tracker.jobs(run_id, version=run_version(run))
        except GitHubError:
            jobs = None
        return jobs, clone.calls if clone is not None else 0

    def annotations_task(job: Obj) -> tuple[Any, int]:
        task_tracker, clone = _task_tracker(base, tracker)
        try:
            reasons = failure_reasons(
                task_tracker.annotations(
                    integer(job, "id") or 0, final=completed(job)
                )
            )
        except GitHubError:
            reasons = []
        return reasons, clone.calls if clone is not None else 0

    def log_task(job: Obj) -> tuple[Any, int]:
        task_tracker, clone = _task_tracker(base, tracker)
        try:
            recorded = outcome_class(
                task_tracker.log(integer(job, "id") or 0, final=completed(job))
            )
        except GitHubError:
            recorded = {}
        return recorded, clone.calls if clone is not None else 0

    jobs_by_index: dict[int, list[Obj] | None] = {}
    errors_by_index: dict[int, list[str]] = {}
    recorded_by_index: dict[int, dict[str, str]] = {}
    total_calls = 0
    with ThreadPoolExecutor(
        max_workers=FAILURE_WORKERS, thread_name_prefix="baste-failures"
    ) as pool:
        pending_jobs: dict[Future[tuple[list[Obj] | None, int]], int] = {}
        pending_details: dict[Future[tuple[Any, int]], tuple[int, str]] = {}
        for index, run in enumerate(candidates):
            run_id = integer(run, "id")
            if run_id is None:
                jobs_by_index[index] = None
                continue
            pending_jobs[pool.submit(jobs_task, run_id, run)] = index
        while pending_jobs or pending_details:
            done, _ = wait(
                [*pending_jobs, *pending_details], return_when=FIRST_COMPLETED
            )
            for future in done:
                if future in pending_jobs:
                    index = pending_jobs.pop(future)
                    jobs, calls = future.result()
                    total_calls += calls
                    jobs_by_index[index] = jobs
                    if jobs is None:
                        continue
                    job, _step = first_failed_step(jobs)
                    failing = _job_named(jobs, job) if job else None
                    persist = _job_named(jobs, PERSIST_JOB)
                    if failing is not None:
                        pending_details[pool.submit(annotations_task, failing)] = (
                            index,
                            "annotations",
                        )
                    if persist is not None:
                        pending_details[pool.submit(log_task, persist)] = (index, "log")
                else:
                    index, kind = pending_details.pop(future)
                    value, calls = future.result()
                    total_calls += calls
                    if kind == "annotations":
                        errors_by_index[index] = value
                    else:
                        recorded_by_index[index] = value
    if isinstance(getattr(base, "calls", None), int):
        base.calls += total_calls
    rows: list[WorkerFailure] = []
    for index, run in enumerate(candidates):
        jobs = jobs_by_index.get(index)
        run_id = integer(run, "id")
        if jobs is None or run_id is None:
            continue
        # Deliberately unguarded: assembly errors are programming
        # errors, and the sequential path propagated them. Swallowing
        # them here once hid a missing run_id argument by dropping
        # every row instead of failing one candidate loudly.
        rows.append(
            _assemble_failure(
                run_id,
                run,
                jobs,
                errors_by_index.get(index, []),
                recorded_by_index.get(index, {}),
            )
        )
    return rows


def group(failures: list[WorkerFailure]) -> list[FailureGroup]:
    groups: dict[tuple[str, str], FailureGroup] = {}
    for row in failures:
        groups.setdefault((row.job, row.step), FailureGroup(row.job, row.step)).runs.append(row)
    return sorted(groups.values(), key=lambda entry: (-len(entry.runs), entry.job, entry.step))
