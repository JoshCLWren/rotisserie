"""Rank proven current-main candidates; canonical authorization remains decisive."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import factory_main_health as health
from factory_main_health_policy import failed_run_jobs
from factory_merge_guard import active_owner_labels, head_contains_main, hold_labels
from factory_review_controller_checks import interpret_reported_checks, is_factory_job_check


@dataclass(frozen=True)
class Candidate:
    pr: int
    head: str
    labels: tuple[str, ...]


@dataclass(frozen=True)
class Ready:
    candidate: Candidate
    ready_at: datetime
    created_at: datetime


def ordered(candidates: list[Ready]) -> list[Candidate]:
    """First to become eligible wins; PR age only breaks an actual tie."""
    return [
        ready.candidate
        for ready in sorted(
            candidates, key=lambda row: (row.ready_at, row.created_at, row.candidate.pr)
        )
    ]


def stamp(value: object) -> datetime:
    if not isinstance(value, str):
        raise ValueError("timestamp is missing")
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("timestamp is missing its timezone")
    return parsed


def read_json(*command: str, statuses: tuple[int, ...] = (0,)) -> object:
    result = subprocess.run(command, text=True, capture_output=True, timeout=60, check=False)
    if result.returncode not in statuses:
        raise ValueError(result.stderr.strip() or "command failed")
    return json.loads(result.stdout)


def authorize(pr: int, head: str) -> dict:
    result = read_json(
        sys.executable,
        str(Path(__file__).with_name("factory-review-controller.py")),
        "authorized",
        "--pr",
        str(pr),
        "--expected-head",
        head,
        "--no-demote",
    )
    if not isinstance(result, dict):
        raise ValueError("authorization is unavailable")
    return result


def check_times(rows: object, advisory: set[str]) -> datetime:
    if interpret_reported_checks(rows, advisory=advisory)["decision"] != "pass":
        raise ValueError("reported checks are not green")
    if not isinstance(rows, list):
        raise ValueError("check listing unavailable")
    times = [
        stamp(row.get("completedAt"))
        for row in rows
        if isinstance(row, dict)
        and row.get("name") not in advisory
        and not is_factory_job_check(str(row.get("name", "")))
    ]
    if not times:
        raise ValueError("no passing product check timestamps")
    return max(times)


def repaired_main_jobs(repo: str, main: str, product: health.Health) -> bool:
    """A skipped check is not evidence that the same failing main job is fixed."""
    baseline = health.evaluate(repo, main)
    if baseline["state"] != "red":
        return False
    passing = {
        run["workflow"]: run["id"] for run in product["runs"] if run["conclusion"] == "success"
    }
    witnessed = False
    for run in baseline["runs"]:
        if run["conclusion"] in health.PASS_CONCLUSIONS:
            continue
        failures = {
            job["name"]
            for job in failed_run_jobs(health.failed_jobs_page(repo, run["id"]))
            if job["name"].rsplit(" / ", 1)[-1].casefold() != "ci summary"
        }
        winner_run = passing.get(run["workflow"])
        if not failures or winner_run is None:
            return False
        names = {
            job["name"]
            for job in health.complete_jobs_page(health.failed_jobs_page(repo, winner_run))
            if isinstance(job, dict)
            and job.get("status") == "completed"
            and job.get("conclusion") == "success"
        }
        if not failures <= names:
            return False
        witnessed = True
    return witnessed


def _wait(pr: int, reason: str) -> tuple[None, str]:
    """A silent skip leaves an approved pull request stuck with nothing to read."""
    print(f"PR #{pr} waits: {reason}", file=sys.stderr)
    return None, "wait"


def eligible(
    repo: str, candidate: Candidate, main: str, main_state: str
) -> tuple[Ready | None, str]:
    """Return proven readiness and exactly one of direct, sync, verify, or wait."""
    repair = "main-breakage" in candidate.labels
    if main_state not in ("green", "red") or (main_state == "red" and not repair):
        return _wait(candidate.pr, "main state does not admit it")
    if hold_labels(candidate.labels) or active_owner_labels(candidate.labels):
        return _wait(candidate.pr, "hold or owner label")
    view = read_json(
        "gh",
        "pr",
        "view",
        str(candidate.pr),
        "--repo",
        repo,
        "--json",
        "state,isDraft,headRefOid,headRefName,baseRefName,mergeable,createdAt,labels,isCrossRepository",
    )
    if not isinstance(view, dict):
        return _wait(candidate.pr, "pull view unavailable")
    labels = [row["name"] for row in view["labels"]]
    if (
        view.get("state") != "OPEN"
        or view.get("isDraft") is not False
        or view.get("headRefOid") != candidate.head
        or view.get("baseRefName") != "main"
        or view.get("mergeable") != "MERGEABLE"
        or "factory:ready" not in labels
        or hold_labels(labels)
        or active_owner_labels(labels)
        or (main_state == "red" and "main-breakage" not in labels)
    ):
        return _wait(candidate.pr, "state, head, mergeability or labels changed")
    current = head_contains_main(repo, main, candidate.head)
    advisory = {
        name.strip() for name in os.getenv("FACTORY_ADVISORY_CHECKS", "").split(",") if name.strip()
    }
    checks = check_times(
        read_json(
            "gh",
            "pr",
            "checks",
            str(candidate.pr),
            "--repo",
            repo,
            "--json",
            "name,state,completedAt",
            statuses=(0, 1, 8),
        ),
        advisory,
    )
    gate = authorize(candidate.pr, candidate.head)
    if (
        gate.get("decision") != "pass"
        or gate.get("authorized") is not True
        or gate.get("head") != candidate.head
    ):
        return _wait(candidate.pr, f"authorization {gate.get('decision')}: {gate.get('reason')}")
    approval_at = stamp(gate.get("approval_state", {}).get("submitted_at"))
    ready = Ready(
        Candidate(candidate.pr, candidate.head, tuple(labels)),
        max(approval_at, checks),
        stamp(view.get("createdAt")),
    )
    if not current:
        return (
            (ready, "sync")
            if view.get("isCrossRepository") is False
            else _wait(candidate.pr, "stale head on a fork")
        )
    if main_state == "red":
        # Branch/path-scoped PR checks alone cannot prove red main's full
        # product workflows are repaired. Reuse exact-head product evidence.
        product = health.evaluate(repo, candidate.head)
        if product["state"] == "unverified" and view.get("isCrossRepository") is False:
            return ready, "verify"
        if (
            product["state"] != "green"
            or any(run["conclusion"] != "success" for run in product["runs"])
            or not repaired_main_jobs(repo, main, product)
        ):
            return _wait(candidate.pr, "red main: preview did not prove the repair")
    return ready, "direct"


def parse_rows(path: Path) -> list[Candidate]:
    candidates = []
    for row in path.read_text(encoding="utf-8").splitlines():
        pr, head, labels = row.split("\t")
        candidates.append(Candidate(int(pr), head, tuple(labels.split(","))))
    return candidates


def plan(repo: str, main: str, main_state: str, candidates: list[Candidate]) -> dict:
    work: dict[str, list[Ready]] = {"direct": [], "sync": [], "verify": []}
    for candidate in candidates:
        try:
            ready, action = eligible(repo, candidate, main, main_state)
        except (
            ValueError,
            KeyError,
            AttributeError,
            TypeError,
            OSError,
            subprocess.TimeoutExpired,
            RuntimeError,
        ) as exc:
            print(
                f"PR #{candidate.pr} not eligible for the current-main race: {exc}", file=sys.stderr
            )
            continue
        if ready:
            work[action].append(ready)
    return {
        action: [
            {"pr": row.pr, "head": row.head, "labels": list(row.labels)} for row in ordered(entries)
        ]
        for action, entries in work.items()
    }


def prepare(repo: str, candidate: Candidate, main: str, main_state: str, action: str) -> object:
    """Spend a bounded sync or missing-product-CI request without a main claim."""
    latest = health.evaluate(repo)
    if latest["sha"] != main or latest["state"] != main_state:
        return {"action": "wait", "reason": "main moved or changed health"}
    claim = health.read_claim(repo, main)
    if claim is not None and not health.claim_is_stale(claim["created"], time.time()):
        return {"action": "wait", "reason": "main moved, changed health, or is claimed"}
    ready, current_action = eligible(repo, candidate, main, main_state)
    if not ready or current_action != action:
        return {"action": "wait", "reason": "the candidate changed"}
    if action == "sync":
        from factory_branch_sync import GhHub, trusted_sync

        # Existing shared store target lease and expected-head CAS, no force.
        view = GhHub(repo).pull(candidate.pr)
        if (
            view.head != candidate.head
            or view.labels != frozenset(ready.candidate.labels)
            or view.base != "main"
        ):
            return {"action": "wait", "reason": "the candidate changed before sync"}
        return trusted_sync(
            repo, view, holder=f"race-sync-{os.environ.get('GITHUB_RUN_ID', 'local')}"
        ).to_dict()
    view = read_json(
        "gh",
        "pr",
        "view",
        str(candidate.pr),
        "--repo",
        repo,
        "--json",
        "headRefName,headRefOid,isCrossRepository",
    )
    if (
        not isinstance(view, dict)
        or view.get("headRefOid") != candidate.head
        or view.get("isCrossRepository") is not False
        or not isinstance(view.get("headRefName"), str)
        or not view["headRefName"]
    ):
        return {"action": "wait", "reason": "the candidate changed before verification"}
    dispatched = health.dispatch_verification(
        repo, health.evaluate(repo, candidate.head), branch=view["headRefName"]
    )
    return {"action": "verify", "dispatched": dispatched}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--main", required=True)
    parser.add_argument("--main-state", required=True)
    parser.add_argument("--ready", type=Path, required=True)
    parser.add_argument("--prepare", choices=("sync", "verify"))
    args = parser.parse_args()
    candidates = parse_rows(args.ready)
    if args.prepare:
        limit = 5 if args.prepare == "sync" else 1
        result = []
        for row in candidates[:limit]:
            try:
                outcome = prepare(args.repo, row, args.main, args.main_state, args.prepare)
            except (
                ValueError,
                KeyError,
                AttributeError,
                TypeError,
                OSError,
                subprocess.TimeoutExpired,
                RuntimeError,
            ) as exc:
                outcome = {"action": "wait", "reason": str(exc)}
            result.append({"pr": row.pr, "outcome": outcome})
    else:
        result = plan(args.repo, args.main, args.main_state, candidates)
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    with __import__("contextlib").suppress(ImportError):
        __import__("factory_crash").install()
    raise SystemExit(main())
