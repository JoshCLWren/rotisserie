#!/usr/bin/env python3
"""Exact-SHA product CI health for ``main`` and the serialized merge gate.

Every factory merge route (the ready-merge drain and the workers' canonical
merge route) goes through this module, so merges are serialized and each
resulting ``main`` commit is verified before the next merge:

* ``classify`` turns the product CI runs recorded on one exact ``main`` SHA into
  ``green``, ``pending``, ``red`` or ``unverified``. No run means *unverified*,
  never green: factory merges use ``GITHUB_TOKEN``, which fires no push event,
  so a merged ``main`` has no CI until something dispatches it.
* ``merge_decision`` admits a merge only onto a verified green ``main``. A red
  ``main`` admits main-breakage repairs, or an unlabeled repair candidate when
  the caller will prove its merged tree green first, so a broken ``main`` cannot
  deadlock the merge system.
* ``claim`` takes an atomic, exclusive merge claim on the exact ``main`` SHA (an
  annotated tag ref; GitHub refuses a second create), so two merge actors that
  both saw the same green ``main`` cannot both merge onto it.
* ``after-merge`` releases the claim and dispatches product CI on the new
  ``main`` (deduplicated), so the next merge waits for its verification.
* ``recover_failed_main_run`` classifies the newest failed ``main`` run and
  spends at most one failed-job rerun when it is a single-job flake. A rerun
  is never health evidence: merges stay closed until a later read is green.

The pure classification and decision rules live in the sibling
``factory_main_health_policy`` module; this file owns GitHub I/O, claims and
the CLI. Every worker stages both files beside each other in its trusted dir.

Durable evidence is the CI runs on the exact ``main`` SHA themselves.

The product CI workflow files come from ``FACTORY_MAIN_CI_WORKFLOWS`` (comma
list of workflow file names, default ``ci.yml``). Each must accept
``workflow_dispatch``; a path-filtered workflow is still dispatchable.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from factory_main_health_policy import (  # noqa: E402
    CLAIM_PREFIX,
    CLAIM_TTL_SECONDS,
    PASS_CONCLUSIONS,
    RERUN_ATTEMPT_LIMIT,
    Health,
    claim_is_stale,
    classify,
    complete_jobs_page,
    configured_workflows,
    flake_recovery,
    merge_decision,
    summarize,
)

TAGGER = {
    "name": "github-actions[bot]",
    "email": "41898282+github-actions[bot]@users.noreply.github.com",
}


# --- GitHub I/O (thin; everything above is pure) -----------------------------


class GitHubError(RuntimeError):
    """A gh call failed."""


def _gh(args: list[str], *, payload: object | None = None) -> str:
    proc = subprocess.run(
        ["gh", *args],
        input=json.dumps(payload) if payload is not None else None,
        text=True,
        capture_output=True,
        check=False,
    )
    if proc.returncode:
        raise GitHubError(proc.stderr.strip() or f"gh {' '.join(args[:2])} failed")
    return proc.stdout


def _api(path: str, *, method: str = "GET", payload: object | None = None) -> object:
    args = ["api", "-X", method, path]
    if payload is not None:
        args += ["--input", "-"]
    out = _gh(args, payload=payload)
    return json.loads(out) if out.strip() else None


def main_sha(repo: str, branch: str = "main") -> str:
    data = _api(f"repos/{repo}/commits/{branch}")
    sha = str(data.get("sha") or "") if isinstance(data, Mapping) else ""
    if len(sha) != 40:
        raise GitHubError(f"could not resolve {branch} of {repo}")
    return sha


def fetch_runs(repo: str, sha: str, workflows: Sequence[str]) -> list[object]:
    """One call per configured workflow, filtered to the exact SHA."""
    pages: list[object] = []
    for name in workflows:
        pages.append(_api(f"repos/{repo}/actions/workflows/{name}/runs?head_sha={sha}&per_page=100"))
    return pages


def evaluate(
    repo: str,
    sha: str | None = None,
    workflows: Sequence[str] | None = None,
    *,
    runs: object | None = None,
) -> Health:
    """Classify main; ``runs`` lets a caller hand over an already fetched payload."""
    names = tuple(workflows) if workflows else configured_workflows()
    target = sha or main_sha(repo)
    payload = runs if runs is not None else fetch_runs(repo, target, names)
    return classify(payload, target, names)


def dispatch_verification(repo: str, health: Health, branch: str = "main") -> list[str]:
    """Dispatch each missing product CI workflow on ``branch``; returns what ran.

    Only an *unverified* SHA is dispatched (a pending or completed run already
    exists otherwise), and only the workflows with no run, so repeated drains
    do not stack duplicate CI.
    """
    if health["state"] != "unverified":
        return []
    dispatched: list[str] = []
    for name in health["missing"]:
        _gh(["workflow", "run", name, "--repo", repo, "--ref", branch])
        dispatched.append(name)
    return dispatched


def run_details(repo: str, run_id: int) -> Mapping[str, object]:
    """One workflow run's live metadata: exact commit, status and attempt."""
    data = _api(f"repos/{repo}/actions/runs/{run_id}")
    if not isinstance(data, Mapping):
        raise GitHubError(f"workflow run {run_id} response is not an object")
    return data


def failed_jobs_page(repo: str, run_id: int) -> object:
    """The latest-attempt jobs page for one run; the pure policy classifies it."""
    page = _api(f"repos/{repo}/actions/runs/{run_id}/jobs?filter=latest&per_page=100")
    try:
        complete_jobs_page(page)
    except ValueError as exc:
        raise GitHubError(f"run {run_id}: {exc}") from exc
    return page


def rerun_failed_jobs(repo: str, run_id: int) -> None:
    """Spend this run's single failed-job rerun through the Actions API."""
    _gh(["api", "-X", "POST", f"repos/{repo}/actions/runs/{run_id}/rerun-failed-jobs"])


def recover_failed_main_run(repo: str, health: Health) -> dict[str, object]:
    """Classify the newest failed ``main`` run and spend at most one rerun.

    A ``rerun`` result is not health evidence: the caller must keep merges
    closed until a later read sees the rerun's verdict. Every ``stop`` result
    quotes the run and failed job identities for the lane report.
    """
    failed_runs = [
        row
        for row in health["runs"]
        if row["status"] == "completed" and row["conclusion"] not in PASS_CONCLUSIONS
    ]
    if not failed_runs:
        return {"action": "stop", "failed_jobs": [],
                "reason": "main is red but no completed failed run is identifiable"}
    if len(failed_runs) > 1:
        ids = ", ".join(str(row["id"]) for row in failed_runs)
        return {"action": "stop", "failed_jobs": [],
                "reason": f"multiple failed main runs ({ids}); not a single-job flake"}
    newest = failed_runs[0]
    run_id = int(newest["id"])
    details = run_details(repo, run_id)
    if details.get("head_sha") != health["sha"] or details.get("status") != "completed":
        return {"action": "stop", "run": run_id, "failed_jobs": [],
                "reason": f"run {run_id} no longer describes red main {health['sha'][:12]}"}
    attempt = details.get("run_attempt")
    attempt = attempt if isinstance(attempt, int) else 0
    # Read the jobs page only while a rerun is still possible; a spent attempt
    # stops from the attempt number alone.
    jobs_page = (
        failed_jobs_page(repo, run_id)
        if 1 <= attempt <= RERUN_ATTEMPT_LIMIT
        else None
    )
    decision = flake_recovery(jobs_page, run_attempt=attempt)
    result: dict[str, object] = {"run": run_id, "workflow": newest["workflow"], **decision}
    if decision["action"] == "rerun":
        try:
            rerun_failed_jobs(repo, run_id)
        except GitHubError as exc:
            result.update(action="stop", reason=f"rerun of run {run_id} was refused: {exc}")
            return result
        result["reason"] = (
            f"run {run_id} ({newest['workflow']}) failed only {decision['failed_jobs']!r} "
            f"on attempt {attempt}; requested exactly one failed-job rerun. Merges wait "
            "for its verdict; a red rerun stops the lane."
        )
    return result


def _claim_ref(sha: str) -> str:
    return f"tags/{CLAIM_PREFIX}{sha}"


def read_claim(repo: str, sha: str) -> dict[str, str] | None:
    try:
        ref = _api(f"repos/{repo}/git/ref/{_claim_ref(sha)}")
    except GitHubError as exc:
        if "404" in str(exc) or "Not Found" in str(exc):
            return None
        raise
    obj = ref.get("object") if isinstance(ref, Mapping) else None
    if not isinstance(obj, Mapping) or obj.get("type") != "tag":
        return {"created": "", "message": ""}
    tag = _api(f"repos/{repo}/git/tags/{obj.get('sha')}")
    if not isinstance(tag, Mapping):
        return {"created": "", "message": ""}
    tagger = tag.get("tagger") if isinstance(tag.get("tagger"), Mapping) else {}
    assert isinstance(tagger, Mapping)
    return {"created": str(tagger.get("date") or ""), "message": str(tag.get("message") or "")}


def release_claim(repo: str, sha: str) -> bool:
    try:
        _gh(["api", "-X", "DELETE", f"repos/{repo}/git/refs/{_claim_ref(sha)}"])
    except GitHubError as exc:
        if "404" in str(exc) or "Not Found" in str(exc) or "Reference does not exist" in str(exc):
            return False
        raise
    return True


def acquire_claim(repo: str, sha: str, pr: int, *, now: float | None = None) -> bool:
    """Atomically claim the right to merge onto ``sha``; False if another holds it."""
    stamp = now if now is not None else time.time()
    existing = read_claim(repo, sha)
    if existing is not None:
        if not claim_is_stale(existing["created"], stamp, CLAIM_TTL_SECONDS):
            return False
        release_claim(repo, sha)
    tag = _api(
        f"repos/{repo}/git/tags",
        method="POST",
        payload={
            "tag": f"{CLAIM_PREFIX}{sha}",
            "message": f"factory merge claim: pr={pr} run={os.environ.get('GITHUB_RUN_ID', '')}",
            "object": sha,
            "type": "commit",
            "tagger": {**TAGGER, "date": datetime.fromtimestamp(stamp, UTC).isoformat()},
        },
    )
    tag_sha = str(tag.get("sha") or "") if isinstance(tag, Mapping) else ""
    if not tag_sha:
        raise GitHubError("claim tag object was not created")
    try:
        _api(f"repos/{repo}/git/refs", method="POST",
             payload={"ref": f"refs/{_claim_ref(sha)}", "sha": tag_sha})
    except GitHubError as exc:
        if "422" in str(exc) or "already exists" in str(exc):
            return False
        raise
    return True


_CLAIM_OWNER = re.compile(r"pr=(\d+)(?:\s+run=(\S*))?")


def _claim_owner(message: str) -> tuple[int, str] | None:
    """The PR and run recorded in a claim's tag message, if it names them."""
    found = _CLAIM_OWNER.search(message)
    if found is None:
        return None
    return int(found.group(1)), found.group(2) or ""


def _claim_time(created: str) -> float | None:
    try:
        return datetime.fromisoformat(created.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def renew_claim(repo: str, sha: str, pr: int, *, now: float | None = None) -> bool:
    """Extend our claim on ``sha`` in place; False if another actor holds it.

    A release-then-acquire renewal leaves the claim absent for two API calls,
    and a concurrent drain that reads that gap takes it: the first probe then
    aborts while its merge-preview CI is still running. Renewal instead creates
    a fresh tag object and updates the same ref once, so the claim is never
    absent, and only when it is near expiry (the poll can run for an hour).
    """
    stamp = now if now is not None else time.time()
    claim = read_claim(repo, sha)
    if claim is None or claim_is_stale(claim["created"], stamp, CLAIM_TTL_SECONDS):
        # Never take a claim for a main that already moved: the preview this
        # caller validated would no longer describe the landing tree.
        if main_sha(repo) != sha:
            return False
        return acquire_claim(repo, sha, pr, now=stamp)
    owner = _claim_owner(claim["message"])
    run_id = os.environ.get("GITHUB_RUN_ID", "")
    if owner is None or owner[0] != pr or (run_id and owner[1] and owner[1] != run_id):
        return False
    created = _claim_time(claim["created"])
    if created is not None and stamp - created < CLAIM_TTL_SECONDS / 2:
        return True
    tag = _api(
        f"repos/{repo}/git/tags",
        method="POST",
        payload={
            "tag": f"{CLAIM_PREFIX}{sha}",
            "message": claim["message"],
            "object": sha,
            "type": "commit",
            "tagger": {**TAGGER, "date": datetime.fromtimestamp(stamp, UTC).isoformat()},
        },
    )
    tag_sha = str(tag.get("sha") or "") if isinstance(tag, Mapping) else ""
    if not tag_sha:
        raise GitHubError("claim renewal tag object was not created")
    try:
        _api(
            f"repos/{repo}/git/refs/{_claim_ref(sha)}",
            method="PATCH",
            payload={"sha": tag_sha, "force": True},
        )
    except GitHubError as exc:
        if "404" in str(exc) or "422" in str(exc) or "Not Found" in str(exc):
            return False
        raise
    return True


def pr_labels(repo: str, pr: int) -> list[str]:
    data = _api(f"repos/{repo}/issues/{pr}")
    labels = data.get("labels") if isinstance(data, Mapping) else None
    return [str(item.get("name")) for item in labels or [] if isinstance(item, Mapping)]


def gate(
    repo: str,
    pr: int,
    *,
    labels: Sequence[str] | None = None,
    health: Health | None = None,
    preview: bool = False,
) -> dict[str, object]:
    """Evaluate ``main`` for one candidate PR and claim the merge if admitted.

    ``labels`` (from the caller's ready-PR listing) and ``health`` (the drain's
    snapshot from earlier in the same run) avoid re-fetching. A snapshot is
    reused only while main's SHA is unchanged; that one cheap read is what keeps
    the claim bound to the commit actually on ``main``.
    """
    current = main_sha(repo)
    if health is None or health["sha"] != current:
        health = evaluate(repo, current)
    labels = labels if labels is not None else pr_labels(repo, pr)
    decision = merge_decision(health, labels, preview=preview)
    dispatched = dispatch_verification(repo, health)
    result: dict[str, object] = {
        **decision,
        "main": health,
        "dispatched": dispatched,
        "claimed": False,
    }
    if not decision["allow"]:
        return result
    if not acquire_claim(repo, health["sha"], pr):
        result.update(allow=False, lane="none",
                      reason=f"another merge already claimed main {health['sha'][:12]}")
        return result
    result["claimed"] = True
    return result


def after_merge(repo: str, previous: str) -> dict[str, object]:
    """Release the claim on ``previous`` and dispatch CI for the resulting main."""
    released = release_claim(repo, previous)
    health = evaluate(repo)
    dispatched = dispatch_verification(repo, health) if health["sha"] != previous else []
    return {"released": released, "main": health, "dispatched": dispatched}


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--sha", help="legacy: summarize stdin workflow runs for this SHA")
    sub = parser.add_subparsers(dest="command")
    for name in ("evaluate", "ensure-verification"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--repo", required=True)
        cmd.add_argument("--sha", dest="target")
    cmd = sub.add_parser("gate")
    cmd.add_argument("--repo", required=True)
    cmd.add_argument("--pr", type=int, required=True)
    cmd.add_argument("--labels", help="comma list from the caller's PR listing (skips a fetch)")
    cmd.add_argument(
        "--health-file", type=Path, help="this run's evaluate/ensure-verification JSON"
    )
    cmd.add_argument("--repair-preview", action="store_true", help="require green preview")
    cmd = sub.add_parser("after-merge")
    cmd.add_argument("--repo", required=True)
    cmd.add_argument("--previous", required=True)
    cmd = sub.add_parser("release")
    cmd.add_argument("--repo", required=True)
    cmd.add_argument("--sha", dest="target", required=True)
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        if args.command is None:
            if not args.sha:
                print("--sha or a subcommand is required", file=sys.stderr)
                return 2
            print(json.dumps(summarize(json.load(sys.stdin), args.sha), sort_keys=True))
            return 0
        if args.command == "evaluate":
            out: object = evaluate(args.repo, args.target)
        elif args.command == "ensure-verification":
            health = evaluate(args.repo, args.target)
            dispatched = dispatch_verification(args.repo, health)
            main_record: Mapping[str, object] = health
            recovery: dict[str, object] = {}
            if health["state"] == "red" and not args.target:
                try:
                    recovery = recover_failed_main_run(args.repo, health)
                except GitHubError as exc:
                    recovery = {"action": "stop", "failed_jobs": [],
                                "reason": f"flake classification unavailable: {exc}"}
                if recovery.get("action") == "rerun":
                    # A rerun is pending, never green: the next read is the only
                    # evidence that may reopen the merge lane.
                    main_record = {
                        **health,
                        "state": "pending",
                        "explanation": f"main {health['sha'][:12]} is red; {recovery['reason']}",
                    }
            out = {"main": main_record, "dispatched": dispatched}
            if recovery:
                out["recovery"] = recovery
            if main_record["state"] in {"red", "green"} and not args.target:
                from factory_main_repair_owner import ensure

                try:
                    out["repair_owner"] = ensure(args.repo, health)
                except GitHubError as exc:
                    # Failure to publish or reconcile is never evidence that main is healthy.
                    out["repair_owner"] = {"state": "unavailable", "reason": str(exc)}
        elif args.command == "gate":
            labels = None if args.labels is None else [x for x in args.labels.split(",") if x]
            snapshot = None
            if args.health_file is not None:
                loaded = json.loads(args.health_file.read_text(encoding="utf-8"))
                snapshot = loaded.get("main", loaded) if isinstance(loaded, dict) else None
            out = gate(args.repo, args.pr, labels=labels, health=snapshot,
                       preview=args.repair_preview)
        elif args.command == "after-merge":
            out = after_merge(args.repo, args.previous)
        else:
            out = {"released": release_claim(args.repo, args.target)}
    except (json.JSONDecodeError, ValueError) as exc:
        print(f"invalid workflow-runs response: {exc}", file=sys.stderr)
        return 2
    except GitHubError as exc:
        print(f"GitHub unavailable: {exc}", file=sys.stderr)
        return 3
    print(json.dumps(out, sort_keys=True))
    return 0


if __name__ == "__main__":
    with __import__("contextlib").suppress(ImportError):
        __import__("factory_crash").install()
    raise SystemExit(main())
