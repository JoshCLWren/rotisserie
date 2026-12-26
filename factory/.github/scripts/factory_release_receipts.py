"""Record and read how each claim ended, in the factory store.

A worker cannot reach the store, so it logs one ``FACTORY_RELEASE`` line per
target it lets go. The trusted post-session step reads the finished job's log
and records each release against the exact claim, before that claim is
discharged. Retry limits and split handoffs read the records from here.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

import factory_turso_core as core
from factory_outcome_reconcile import FACTORY_JOB, _job_name, gh_api


class RetryHistoryUnavailable(RuntimeError):
    """No authoritative retry evidence; trying other workers cannot help."""

    pass_level = True


EVENT = "target_released"
ORIGIN = "github-actions"

_FIELDS = (
    r"(?P<kind>issue|pr)-(?P<number>[1-9]\d*):(?P<epoch>\d{10}):(?P<reason>[a-z0-9-]+)"
    r"(?::sha=(?P<sha>[0-9a-fA-F]{7,40}))?"
    r"(?::stage=(?P<stage>factory:[a-z-]+))?"
    r"(?::conflicted=(?P<conflicted>[01]))?"
)


@dataclass(frozen=True)
class Release:
    """One target a worker let go, and why."""

    kind: str
    number: int
    epoch: int
    reason: str
    sha: str | None = None
    stage: str | None = None
    conflicted: bool | None = None


def parse(log: str, worker: str) -> list[Release]:
    """Every release the wrapper of exactly this worker logged, once each."""
    line = re.compile(
        r"(?m)^(?:\d{4}-\d{2}-\d{2}T\S+Z )?\[factory:"
        + re.escape(worker)
        + r"\](?:\[[^\]\r\n]+\])* FACTORY_RELEASE: "
        + _FIELDS
        + r"\s*$"
    )
    found: dict[Release, None] = {}
    for match in line.finditer(log):
        conflicted = match["conflicted"]
        found[
            Release(
                kind=match["kind"],
                number=int(match["number"]),
                epoch=int(match["epoch"]),
                reason=match["reason"],
                sha=match["sha"].lower() if match["sha"] else None,
                stage=match["stage"],
                conflicted=None if conflicted is None else conflicted == "1",
            )
        ] = None
    return list(found)


def _event_id(claim: str, release: Release) -> str:
    return f"target-released:{claim}:{release.kind}-{release.number}:{release.epoch}"


def persist(repo: str, worker: str, claim: str, run: str, releases: Iterable[Release]) -> int:
    """Record releases of targets this exact live claim holds; repeats are ignored."""
    db = core.store()
    held = {
        int(row["number"])
        for row in db.read(
            "SELECT number FROM factory_lease WHERE repo=:repo AND kind='target'"
            " AND worker=:worker AND claim_id=:claim",
            {"repo": repo, "worker": worker, "claim": claim},
        )
    }
    return record(repo, worker, claim, run, [r for r in releases if r.number in held])


def record(repo: str, worker: str, claim: str, run: str, releases: list[Release]) -> int:
    """Record releases whose custody the caller proved; repeats are ignored."""
    if not releases:
        return 0
    db = core.store()
    statements = [
        core.event_insert(
            repo,
            ORIGIN,
            EVENT,
            {
                "event_id": _event_id(claim, release),
                "worker": worker,
                "claim_id": claim,
                "run_id": run,
                "epoch": release.epoch,
                "reason": release.reason,
                "sha": release.sha,
                "stage": release.stage,
                "conflicted": release.conflicted,
            },
            subject_type=release.kind,
            subject_number=release.number,
        )
        for release in releases
    ]

    def confirmed() -> bool:
        return all(core.event_exists(db, _event_id(claim, release)) for release in releases)

    core.reconciled_batch(db, statements, confirmed)
    if not confirmed():
        raise RuntimeError("Release records were not confirmed; retain the claim")
    return len(releases)


def read(repo: str, cutoff: int, *, number: int | None = None) -> list[dict[str, Any]]:
    """Releases newer than ``cutoff``; an unread configured store is an unknown history."""
    if not core.enabled():
        if core.required():
            raise RuntimeError("Release records unavailable")
        return []
    only = "" if number is None else " AND subject_number=:number"
    params: dict[str, Any] = {"repo": repo, "cutoff": cutoff}
    if number is not None:
        params["number"] = number
    return core.store().read(
        "SELECT subject_type AS kind, subject_number AS number, worker, claim_id AS claim,"
        " run_id AS run, detail ->> 'epoch' AS epoch, detail ->> 'reason' AS reason,"
        " detail ->> 'sha' AS sha, detail ->> 'stage' AS stage,"
        " detail ->> 'conflicted' AS conflicted"
        " FROM factory_state_events WHERE repo=:repo AND event_type='target_released'"
        " AND origin='github-actions' AND created_at > :cutoff AND detail ->> 'epoch' > :cutoff"
        + only
        + " ORDER BY created_at, id",
        params,
    )


def main() -> None:
    """Read the exact completed factory job of this run attempt and record its releases."""
    repo = os.environ["GITHUB_REPOSITORY"]
    run = os.environ["GITHUB_RUN_ID"]
    attempt = os.environ["GITHUB_RUN_ATTEMPT"]
    worker = os.environ["FACTORY_WORKER"]
    assignment = json.loads(os.environ["FACTORY_ASSIGNMENT"])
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
        raise ValueError("Invalid release identity")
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
    persist(repo, worker, claim, run, parse(log, worker))


if __name__ == "__main__":
    __import__("factory_crash").install()
    main()
