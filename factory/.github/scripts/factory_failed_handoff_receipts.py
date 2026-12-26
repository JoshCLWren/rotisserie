"""Persist and read exact failed issue handoffs from trusted post-session cleanup."""

from __future__ import annotations

import json
import os
import re
import time
from typing import Any

import factory_turso_core as core
from factory_dynamic_outcome import classify, worker_terminal
from factory_outcome_reconcile import FACTORY_JOB, _job_name, gh_api

EVENT = "failed_issue_handoff"


def persist(
    repo: str, worker: str, claim: str, run: str, number: int, epoch: int | None = None
) -> None:
    """Fence the durable event to the active worker and target, bound to this run."""
    epoch = int(time.time()) if epoch is None else epoch
    if not 0 < epoch <= int(time.time()):
        raise RuntimeError("Invalid failed handoff receipt timestamp")
    db = core.store()
    event = f"failed-issue-handoff:{claim}"
    params = dict(
        repo=repo, worker=worker, claim=claim, run=run, number=number, event=event, epoch=epoch
    )
    guard = (
        "EXISTS (SELECT 1 FROM factory_lease WHERE repo=:repo AND kind='worker'"
        " AND worker=:worker AND claim_id=:claim AND detail ->> 'run_id'=:run"
        " AND expires_at > unixepoch())"
        " AND EXISTS (SELECT 1 FROM factory_lease WHERE repo=:repo AND kind='target'"
        " AND worker=:worker AND claim_id=:claim AND number=:number AND expires_at > unixepoch())"
    )
    statement = core.event_insert(
        repo,
        "github-actions",
        EVENT,
        dict(event_id=event, worker=worker, claim_id=claim, run_id=run, epoch=epoch),
        subject_type="issue",
        subject_number=number,
        guard=(guard, params),
    )

    def confirmed() -> bool:
        return bool(
            db.read(
                "SELECT 1 FROM factory_state_events WHERE repo=:repo AND event_id=:event"
                " AND origin='github-actions' AND event_type='failed_issue_handoff'"
                " AND worker=:worker AND claim_id=:claim AND run_id=:run AND subject_number=:number"
                " AND detail ->> 'epoch'=:epoch",
                params,
            )
        )

    core.reconciled_batch(db, [statement], confirmed)
    if not confirmed():
        raise RuntimeError("Failed issue handoff receipt was not confirmed; retain the claim")


def read(repo: str, cutoff: int) -> list[dict[str, Any]]:
    """Trusted ledger receipts; an unread configured ledger is an unknown history."""
    if not core.enabled():
        if core.required():
            raise RuntimeError("Failed handoff receipt ledger unavailable")
        return []
    return core.store().read(
        "SELECT subject_number AS number, claim_id AS claim, detail ->> 'epoch' AS epoch"
        " FROM factory_state_events WHERE repo=:repo AND origin='github-actions'"
        " AND event_type='failed_issue_handoff' AND created_at > :cutoff"
        " AND detail ->> 'epoch' > :cutoff",
        {"repo": repo, "cutoff": cutoff},
    )


def attempts_with_durable(
    comments: Any, repo: str, now_epoch: int, reset_seconds: int, *, include: bool = True
) -> Any:
    """Parse comment attempts merged with durable receipts (controller seam)."""
    from factory_work_policy import parse_no_diff_attempts_from_comments

    durable = read(repo, now_epoch - reset_seconds) if include else ()
    return parse_no_diff_attempts_from_comments(
        comments, now_epoch=now_epoch, reset_seconds=reset_seconds, durable_failures=durable
    )


def record_for_log(repo: str, worker: str, claim: str, run: str, number: int, log: str) -> None:
    """Count only an exact completed worker's attributable, no-progress issue handoff."""
    line = (
        r"(?m)^(?:\d{4}-\d{2}-\d{2}T\S+Z )?\[factory:"
        + re.escape(worker)
        + r"\]\[source:[^\]\n]+\]\[model:[^\]\n]+\] issue #"
        + str(number)
        + r" agent failed without persisted changes; releasing the lease "
        r"\(agent-failed-handoff\)\s*$"
    )
    if not re.search(line, log):
        return
    claim_line = (
        r"(?m)^(?:\d{4}-\d{2}-\d{2}T\S+Z )?\[factory:"
        + re.escape(worker)
        + r"\]\[source:[^\]\n]+\]\[model:[^\]\n]+\] FACTORY_FAILED_ISSUE_HANDOFF: claim="
        + re.escape(claim)
        + r" issue="
        + str(number)
        + r" epoch=(\d{10})\s*$"
    )
    matches = re.findall(claim_line, log)
    if len(set(matches)) != 1:
        raise RuntimeError("Missing or contradictory exact handoff epoch; retain claim")
    terminal = worker_terminal(log, worker)
    outcome = classify(log)
    if (
        not terminal
        or terminal[0] not in ("work_failure", "unknown_failure")
        or str(outcome.get("worker")) != worker
        or outcome.get("selected_kind") != "issue"
        or str(outcome.get("selected_number")) != str(number)
        or outcome.get("persisted_work")
        or outcome.get("delivery_outcome") != "none"
    ):
        raise RuntimeError("Cannot attest failed issue handoff; retain the claim")
    persist(repo, worker, claim, run, number, int(matches[0]))


def main() -> None:
    """Read the exact run attempt, then inspect the completed factory job before release."""
    repo = os.environ["GITHUB_REPOSITORY"]
    run = os.environ["GITHUB_RUN_ID"]
    attempt = os.environ["GITHUB_RUN_ATTEMPT"]
    worker = os.environ["FACTORY_WORKER"]
    assignment = json.loads(os.environ["FACTORY_ASSIGNMENT"])
    if assignment.get("kind") != "issue":
        return
    claim, number = assignment["claim_id"], assignment["number"]
    if not (
        run.isdecimal()
        and attempt.isdecimal()
        and worker.isdecimal()
        and isinstance(claim, str)
        and claim
        and type(number) is int
        and number > 0
    ):
        raise ValueError("Invalid failed handoff identity")
    result = json.loads(
        gh_api(f"repos/{repo}/actions/runs/{run}/attempts/{attempt}/jobs?per_page=100")
    )
    jobs = result.get("jobs")
    if not isinstance(jobs, list) or result.get("total_count") != len(jobs):
        raise RuntimeError("Incomplete factory job inventory; retain claim")
    factory = [job for job in jobs if _job_name(job) == FACTORY_JOB]
    if (
        len(factory) != 1
        or factory[0].get("status") != "completed"
        or str(factory[0].get("run_id")) != run
        or str(factory[0].get("run_attempt")) != attempt
        or not str(factory[0].get("id")).isdecimal()
    ):
        raise RuntimeError("Cannot identify exact completed factory job; retain claim")
    log = gh_api(f"repos/{repo}/actions/jobs/{factory[0]['id']}/logs", raw=True)
    if not log.strip():
        raise RuntimeError("Empty factory job log; retain claim")
    record_for_log(repo, worker, claim, run, number, log)


if __name__ == "__main__":
    __import__("factory_crash").install()
    main()
