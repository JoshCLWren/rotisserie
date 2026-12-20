"""Pure policy for exact-SHA product CI health and the serialized merge gate.

``factory_main_health`` owns the GitHub I/O and CLI; this companion holds the
deterministic classification and decision rules so they can be tested and
staged without network effects. Durable evidence is the CI runs on the exact
``main`` SHA itself: no run means *unverified*, never green.

A red ``main`` also gets one conservative flake classification: only a single
failed job on the run's first attempt is rerun, once; every other outcome is a
real break. A rerun is never health evidence -- the lane waits for its verdict.
"""

from __future__ import annotations

import os
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from typing import Literal, TypedDict

FAILING_CONCLUSIONS = {
    "action_required",
    "cancelled",
    "failure",
    "startup_failure",
    "timed_out",
}
PASS_CONCLUSIONS = frozenset({"success", "neutral", "skipped"})
# Conclusions a failed-job rerun can actually retry. Anything else (a held
# action_required, an unknown or absent conclusion) is uncertain, not a flake.
RERUNNABLE_CONCLUSIONS = frozenset({"cancelled", "failure", "startup_failure", "timed_out"})
# Events that run product CI on a ``main`` commit. Pull-request runs test a
# merge preview, not the commit on ``main``.
MAIN_EVENTS = frozenset({"push", "workflow_dispatch"})
DEFAULT_WORKFLOWS = ("ci.yml",)
REPAIR_LABEL = "main-breakage"
CLAIM_PREFIX = "factory-merge-claim/"
# A claim outlives one merge plus its bookkeeping; an older one belongs to a
# crashed actor and is reclaimable.
CLAIM_TTL_SECONDS = 900
# One failed-job rerun per red main run. A second red attempt is a real break.
RERUN_ATTEMPT_LIMIT = 1

State = Literal["green", "pending", "red", "unverified"]


class RunSummary(TypedDict):
    id: int
    workflow: str
    event: str
    status: str
    conclusion: str


class Health(TypedDict):
    sha: str
    state: State
    workflows: list[str]
    runs: list[RunSummary]
    failing: list[str]
    pending: list[str]
    missing: list[str]
    explanation: str


class Decision(TypedDict):
    allow: bool
    lane: Literal["normal", "main-repair", "none"]
    reason: str


class JobSummary(TypedDict):
    id: int
    name: str
    conclusion: str


class Recovery(TypedDict):
    action: Literal["rerun", "stop"]
    reason: str
    failed_jobs: list[str]


def workflow_runs(payload: object) -> Iterable[Mapping[str, object]]:
    """Yield workflow runs from one REST page or a slurped page list.

    Raises:
        ValueError: The response does not have the expected GitHub shape.
    """
    pages = payload if isinstance(payload, list) else [payload]
    for page in pages:
        if not isinstance(page, Mapping):
            raise ValueError("workflow-runs response page must be an object")
        runs = page.get("workflow_runs")
        if not isinstance(runs, list):
            raise ValueError("workflow-runs response is missing workflow_runs")
        for run in runs:
            if not isinstance(run, Mapping):
                raise ValueError("workflow run must be an object")
            yield run


def configured_workflows(raw: str | None = None) -> tuple[str, ...]:
    """Product CI workflow files from ``FACTORY_MAIN_CI_WORKFLOWS``."""
    value = os.environ.get("FACTORY_MAIN_CI_WORKFLOWS", "") if raw is None else raw
    names = tuple(dict.fromkeys(part.strip() for part in value.split(",") if part.strip()))
    for name in names:
        if "/" in name or not name.endswith((".yml", ".yaml")):
            raise ValueError(f"invalid product CI workflow file name: {name!r}")
    return names or DEFAULT_WORKFLOWS


def _workflow_file(run: Mapping[str, object]) -> str:
    return str(run.get("path") or "").rsplit("/", 1)[-1]


def classify(
    payload: object, sha: str, workflows: Sequence[str] = DEFAULT_WORKFLOWS
) -> Health:
    """Classify the product CI evidence on one exact ``main`` SHA.

    Only push and workflow_dispatch runs of the configured workflows at ``sha``
    count. Per workflow the newest run (highest id) is the verdict, so a
    re-dispatched run supersedes an earlier flaky one on the same commit. A
    configured workflow with no run leaves ``main`` unverified.

    Precedence: red, then pending, then unverified, then green.
    """
    latest: dict[str, Mapping[str, object]] = {}
    for run in workflow_runs(payload):
        if run.get("head_sha") != sha or run.get("event") not in MAIN_EVENTS:
            continue
        name = _workflow_file(run)
        if name not in workflows:
            continue
        run_id = run.get("id")
        if not isinstance(run_id, int):
            raise ValueError("workflow run is missing its numeric id")
        current = latest.get(name)
        if current is None or int(str(current.get("id"))) < run_id:
            latest[name] = run

    runs: list[RunSummary] = []
    failing: list[str] = []
    pending: list[str] = []
    for name in workflows:
        run = latest.get(name)
        if run is None:
            continue
        status = str(run.get("status") or "")
        conclusion = str(run.get("conclusion") or "").lower()
        run_id = int(str(run.get("id")))
        runs.append(
            RunSummary(
                id=run_id,
                workflow=name,
                event=str(run.get("event") or ""),
                status=status,
                conclusion=conclusion,
            )
        )
        label = f"{name} run {run_id}"
        if status != "completed":
            pending.append(f"{label} ({status or 'queued'})")
        elif conclusion in FAILING_CONCLUSIONS:
            failing.append(f"{label} ({conclusion})")
        elif conclusion not in PASS_CONCLUSIONS:
            failing.append(f"{label} ({conclusion or 'no conclusion'})")
    missing = [name for name in workflows if name not in latest]

    short = sha[:12]
    state: State
    if failing:
        state = "red"
        explanation = f"main {short} failed product CI: {', '.join(failing)}."
    elif pending:
        state = "pending"
        explanation = f"main {short} product CI is still running: {', '.join(pending)}."
    elif missing:
        state = "unverified"
        explanation = (
            f"main {short} has no product CI run for {', '.join(missing)}; "
            "it is unverified until CI is dispatched and passes."
        )
    else:
        state = "green"
        explanation = f"main {short} passed product CI ({len(runs)} workflow(s))."
    return Health(
        sha=sha,
        state=state,
        workflows=list(workflows),
        runs=runs,
        failing=failing,
        pending=pending,
        missing=missing,
        explanation=explanation,
    )


def summarize(payload: object, sha: str) -> dict[str, object]:
    """Legacy counts for push-triggered ``CI`` runs (kept for older callers)."""
    relevant: dict[int, Mapping[str, object]] = {}
    for run in workflow_runs(payload):
        if run.get("name") != "CI" or run.get("event") != "push":
            continue
        if run.get("head_sha") != sha:
            continue
        run_id = run.get("id")
        if not isinstance(run_id, int):
            raise ValueError("workflow run is missing its numeric id")
        relevant[run_id] = run
    failures = [
        f"CI run {run_id} ({str(run.get('conclusion') or '').lower()})"
        for run_id, run in sorted(relevant.items())
        if str(run.get("conclusion") or "").lower() in FAILING_CONCLUSIONS
    ]
    return {"failing": len(failures), "failing_names": ", ".join(failures), "total": len(relevant)}


def merge_decision(health: Health, labels: Iterable[str], *, preview: bool = False) -> Decision:
    """Whether a merge may land onto ``main`` in this health state."""
    repair = REPAIR_LABEL in set(labels)
    short = health["sha"][:12]
    if health["state"] == "green":
        return Decision(allow=True, lane="main-repair" if repair else "normal",
                        reason=f"main {short} is verified green")
    if health["state"] == "red":
        if repair or preview:
            why = f"{REPAIR_LABEL} PRs may repair it" if repair else "preview required"
            return Decision(allow=True, lane="main-repair", reason=f"main {short} is red; {why}")
        return Decision(allow=False, lane="none",
                        reason=f"main {short} is red; only {REPAIR_LABEL} PRs may merge")
    if health["state"] == "pending":
        return Decision(allow=False, lane="none",
                        reason=f"main {short} product CI is still running; merges wait for it")
    return Decision(allow=False, lane="none",
                    reason=f"main {short} is unverified (no product CI run); merges wait for it")


def complete_jobs_page(payload: object) -> list[object]:
    """The jobs of one complete page; a truncated page is unreadable, never a flake.

    GitHub serves at most ``per_page`` jobs per page. When its ``total_count``
    disagrees with the rows returned, or exceeds one page, a second failed job
    may be hidden: the page cannot prove a single-job flake.

    Args:
        payload: The REST ``.../actions/runs/{id}/jobs`` response.

    Returns:
        The page's job rows.

    Raises:
        ValueError: The response is malformed, or GitHub reports more jobs than
            this page holds.

    """
    if not isinstance(payload, Mapping):
        raise ValueError("workflow-jobs response must be an object")
    jobs = payload.get("jobs")
    if not isinstance(jobs, list):
        raise ValueError("workflow-jobs response is missing jobs")
    total = payload.get("total_count")
    if type(total) is not int or total != len(jobs) or total > 100:
        raise ValueError(
            "workflow-jobs page is incomplete "
            f"(total_count={total!r}, jobs on page={len(jobs)}); refusing to classify"
        )
    return jobs


def failed_run_jobs(payload: object) -> list[JobSummary]:
    """Completed failing jobs from one workflow run's jobs page.

    Args:
        payload: The REST ``.../actions/runs/{id}/jobs`` response.

    Returns:
        One summary per completed job whose conclusion is not a pass.

    Raises:
        ValueError: The response does not have the expected GitHub shape, or
            its page is truncated.

    """
    jobs = complete_jobs_page(payload)
    result: list[JobSummary] = []
    for job in jobs:
        if not isinstance(job, Mapping):
            raise ValueError("workflow job must be an object")
        job_id = job.get("id")
        if not isinstance(job_id, int):
            raise ValueError("workflow job is missing its numeric id")
        if job.get("status") != "completed":
            continue
        conclusion = str(job.get("conclusion") or "").lower()
        if conclusion in PASS_CONCLUSIONS:
            continue
        result.append(
            JobSummary(
                id=job_id,
                name=str(job.get("name") or f"job {job_id}"),
                conclusion=conclusion or "no conclusion",
            )
        )
    return result


def flake_recovery(jobs: object, *, run_attempt: int) -> Recovery:
    """Whether one bounded failed-job rerun is safe for a red ``main`` run.

    Conservative by construction: a rerun is requested only when every known
    signal agrees on a single-job flake -- the jobs page is readable, exactly
    one completed job failed, and the run is on its first attempt so the one
    rerun has not been spent. Several failed jobs, a spent rerun, an unreadable
    job list or any other uncertainty classify as a real break: the lane stops
    and reports the quoted job identities instead of merging.

    Args:
        jobs: The failed run's jobs-page payload.
        run_attempt: GitHub's attempt number for that run (1 is the first).

    Returns:
        A ``rerun`` or ``stop`` decision that quotes the failed job names.
    """
    if run_attempt < 1:
        return Recovery(action="stop", failed_jobs=[],
                        reason="run attempt is unknown; classification is uncertain")
    if run_attempt > RERUN_ATTEMPT_LIMIT:
        return Recovery(action="stop", failed_jobs=[],
                        reason=f"run attempt {run_attempt}: the one bounded rerun is spent")
    try:
        failed = failed_run_jobs(jobs)
    except ValueError as exc:
        return Recovery(action="stop", failed_jobs=[],
                        reason=f"cannot classify failed jobs: {exc}")
    names = [job["name"] for job in failed]
    if len(names) != 1:
        detail = ", ".join(names) or "none"
        return Recovery(
            action="stop",
            failed_jobs=names,
            reason=f"expected exactly one failed job, found {len(names)} ({detail})",
        )
    if failed[0]["conclusion"] not in RERUNNABLE_CONCLUSIONS:
        return Recovery(
            action="stop",
            failed_jobs=names,
            reason=(
                f"job {names[0]!r} concluded {failed[0]['conclusion']!r}; "
                "not a rerunnable flake"
            ),
        )
    return Recovery(
        action="rerun",
        failed_jobs=names,
        reason=f"single failed job {names[0]!r} on attempt {run_attempt}; one rerun is safe",
    )


def claim_is_stale(created: str, now: float, ttl: int = CLAIM_TTL_SECONDS) -> bool:
    """Whether a claim tag's ISO-8601 tagger date is older than ``ttl``."""
    try:
        stamp = datetime.fromisoformat(created.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return True
    return now - stamp > ttl
