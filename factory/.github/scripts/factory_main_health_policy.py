"""Pure policy for exact-SHA product CI health and the serialized merge gate.

``factory_main_health`` owns the GitHub I/O and CLI; this companion holds the
deterministic classification and decision rules so they can be tested and
staged without network effects. Durable evidence is the CI runs on the exact
``main`` SHA itself: no run means *unverified*, never green.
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
# Events that run product CI on a ``main`` commit. Pull-request runs test a
# merge preview, not the commit on ``main``.
MAIN_EVENTS = frozenset({"push", "workflow_dispatch"})
DEFAULT_WORKFLOWS = ("ci.yml",)
REPAIR_LABEL = "main-breakage"
CLAIM_PREFIX = "factory-merge-claim/"
# A claim outlives one merge plus its bookkeeping; an older one belongs to a
# crashed actor and is reclaimable.
CLAIM_TTL_SECONDS = 900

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
        elif conclusion not in ("success", "neutral", "skipped"):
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


def claim_is_stale(created: str, now: float, ttl: int = CLAIM_TTL_SECONDS) -> bool:
    """Whether a claim tag's ISO-8601 tagger date is older than ``ttl``."""
    try:
        stamp = datetime.fromisoformat(created.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return True
    return now - stamp > ttl
