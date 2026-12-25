#!/usr/bin/env python3
"""Reconcile picked CI and issue trusted, exact-head source review receipts.

A green picked run publishes Quick Checks, not the applicable required CI
Summary. If full CI is owed, the existing controller dispatches it once.
Unproven, pending or stale evidence never starts a reviewer.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections.abc import Callable, Collection, Mapping, Sequence
from typing import Any
from urllib.parse import quote


QUICK_CHECK = "Quick Checks"
FULL_CHECK = "CI Summary"
CI_WORKFLOW = "ci.yml"
PAGE_SIZE = 100  # GitHub's maximum page for both listings read here

FULL_RUN_DISPATCHED = "full-ci-dispatched"
FULL_RUN_RUNNING = "full-ci-running"
FULL_RUN_HELD = "full-ci-held"
_FAILED = frozenset({"failure", "cancelled", "timed_out", "startup_failure", "stale"})

Fetch = Callable[[str], object]  # reads one repository-relative REST path
Dispatch = Callable[[str], object]  # starts CI_WORKFLOW on one branch
_HEAD = re.compile(r"[0-9a-f]{40}")
_READ_ERRORS = (
    RuntimeError,
    OSError,
    ValueError,
    TypeError,
    KeyError,
    subprocess.SubprocessError,
)


def _object(value: object) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError("GitHub answered with something other than an object")
    return value


def _complete_rows(fetch: Fetch, path: str, key: str) -> list[Mapping[str, Any]]:
    """Every row of a counted listing, or ``ValueError`` when any could be missing."""
    rows: list[Mapping[str, Any]] = []
    page = 1
    while True:
        separator = "&" if "?" in path else "?"
        payload = _object(fetch(f"{path}{separator}per_page={PAGE_SIZE}&page={page}"))
        total, batch = payload.get("total_count"), payload.get(key)
        if not isinstance(total, int) or not isinstance(batch, list):
            raise ValueError(f"unreadable listing {path}")
        rows.extend(_object(row) for row in batch)
        if len(rows) == total:
            return rows
        if len(rows) > total or not batch:
            raise ValueError(f"incomplete listing {path}")
        page += 1


def full_run_missing(names: Collection[str]) -> bool:
    """Whether a head's reported checks are only the picked subset."""
    return QUICK_CHECK in names and FULL_CHECK not in names


def quick_green(runs: Sequence[Mapping[str, Any]]) -> bool:
    """Whether a green picked run may need the outstanding full required CI."""
    if not full_run_missing({str(run.get("name")) for run in runs}):
        return False
    quick = [run for run in runs if run.get("name") == QUICK_CHECK]
    if any(not isinstance(run.get("id"), int) for run in quick):
        return False
    newest = max(quick, key=lambda run: int(run["id"]))
    return newest.get("status") == "completed" and newest.get("conclusion") == "success"


def _open_head(fetch: Fetch, pr: int) -> tuple[Mapping[str, Any], str]:
    pull = _object(fetch(f"pulls/{pr}"))
    head = str(_object(pull.get("head")).get("sha") or "")
    if pull.get("state") != "open" or not _HEAD.fullmatch(head):
        raise ValueError(f"PR #{pr} is not open at a readable head")
    return pull, head


def picked_green_head(fetch: Fetch, pr: int) -> str | None:
    """The PR's current head when only its picked checks ran, and they are green."""
    try:
        _, head = _open_head(fetch, pr)
        if not quick_green(_complete_rows(fetch, f"commits/{head}/check-runs", "check_runs")):
            return None
        return head if _open_head(fetch, pr)[1] == head else None
    except _READ_ERRORS:
        return None


def dispatched_full_state(fetch: Fetch, pr: int) -> str | None:
    """``CI Summary`` of a quick-checked head, read from its exact-SHA check runs.

    GitHub omits ``workflow_dispatch`` checks from a PR's rollup, so ``gh pr
    checks`` never shows the full run the controller starts. ``None`` means this
    read adds nothing and the caller's own answer stands.
    """
    try:
        _, head = _open_head(fetch, pr)
        runs = _complete_rows(fetch, f"commits/{head}/check-runs", "check_runs")
        if not {QUICK_CHECK, FULL_CHECK} <= {str(run.get("name")) for run in runs}:
            return None
        full = [run for run in runs if run.get("name") == FULL_CHECK]
        if any(not isinstance(run.get("id"), int) for run in full):
            return None
        newest = max(full, key=lambda run: int(run["id"]))
        if newest.get("status") != "completed" or ci_run_in_flight(fetch, head):
            return "PENDING"
        if _open_head(fetch, pr)[1] != head:
            return "PENDING"
    except _READ_ERRORS:
        return None
    conclusion = str(newest.get("conclusion"))
    if conclusion == "success":
        return "SUCCESS"
    return "FAILURE" if conclusion in _FAILED else "PENDING"


def ci_run_in_flight(fetch: Fetch, head: str) -> bool:
    """Whether CI is still running at ``head``; raises when that cannot be read."""
    return any(run.get("status") != "completed" for run in _ci_runs(fetch, head))


def _ci_runs(fetch: Fetch, head: str) -> list[Mapping[str, Any]]:
    path = f"actions/workflows/{CI_WORKFLOW}/runs?head_sha={head}"
    return _complete_rows(fetch, path, "workflow_runs")


def full_run_blocker(fetch: Fetch, head: str) -> tuple[str, str] | None:
    """Why CI must not be started again at ``head``, or ``None`` when it may.

    A run in flight will report by itself. A finished dispatched run already
    executed everything, so repeating it could loop for ever; only a cancelled
    one is worth starting again.
    """
    try:
        runs = _ci_runs(fetch, head)
    except _READ_ERRORS as exc:
        return FULL_RUN_HELD, f"CI runs at this head could not be read ({type(exc).__name__})"
    if any(run.get("status") != "completed" for run in runs):
        return FULL_RUN_RUNNING, "a CI run is already in flight at this head"
    if any(
        run.get("event") == "workflow_dispatch" and run.get("conclusion") != "cancelled"
        for run in runs
    ):
        return FULL_RUN_HELD, f"the full CI run finished without publishing {FULL_CHECK}"
    return None


def workflow_dispatcher(run_gh: Callable[[list[str]], object], repo: str) -> Dispatch:
    """The dispatch that starts ``CI_WORKFLOW`` through a caller's own ``gh`` runner."""
    return lambda branch: run_gh(["workflow", "run", CI_WORKFLOW, "--repo", repo, "--ref", branch])


def start_full_run(
    fetch: Fetch, dispatch: Dispatch, *, repo: str, pr: int, head: str
) -> tuple[str, str] | None:
    """Start the full CI run an eligible head still needs, at most once.

    ``None`` means the current head is not waiting on a full run.
    """
    if picked_green_head(fetch, pr) != head:
        return None
    blocker = full_run_blocker(fetch, head)
    if blocker is not None:
        return blocker
    try:
        pull, live = _open_head(fetch, pr)
        source = _object(pull.get("head"))
        branch = str(source.get("ref") or "")
        base = _object(pull.get("base"))
        # A fork's branch name must never select a branch of this repository.
        owner = str(_object(source.get("repo")).get("full_name") or "")
        if owner.casefold() != repo.casefold():
            return FULL_RUN_HELD, "the head is in another repository; its own CI must run"
        if not branch or branch in {
            base.get("ref"),
            _object(base.get("repo")).get("default_branch"),
        }:
            return FULL_RUN_HELD, "the head branch is not a pull request branch"
        # Dispatch takes a branch, not a SHA, so prove the tip just before.
        tip = _object(_object(fetch(f"git/ref/heads/{quote(branch, safe='/')}")).get("object"))
        if live != head or tip.get("sha") != head:
            return FULL_RUN_HELD, "the branch moved past the checked head"
        dispatch(branch)
    except _READ_ERRORS as exc:
        return FULL_RUN_HELD, f"the full CI run could not be started: {exc}"
    return FULL_RUN_DISPATCHED, f"started the full CI run; waiting for {FULL_CHECK}"


def required_check_output(proc: subprocess.CompletedProcess[str]) -> str:
    """Normalize a successful inventory; never turn transport failure into absence."""
    raw, error = proc.stdout.strip(), proc.stderr.strip()
    if proc.returncode == 0 and raw:
        return raw
    if proc.returncode == 1 and raw in ("", "[]") and re.fullmatch(
        r"no (?:required )?checks(?: reported(?: on .+)?)?", error, re.IGNORECASE
    ):
        return "[]"
    # gh checks exits 1 for a failed check and 8 for pending checks, even
    # with valid JSON. Preserve those observations, but never a passing or
    # empty inventory from a nonzero exit, or output accompanying an error.
    if proc.returncode in (1, 8) and raw and not error:
        try:
            rows = json.loads(raw)
        except ValueError:
            rows = None
        if isinstance(rows, list) and rows and all(
            isinstance(row, dict) and isinstance(row.get("state"), str) for row in rows
        ) and any(row["state"] not in {"SUCCESS", "SKIPPED", "NEUTRAL"} for row in rows):
            return raw
    raise RuntimeError("GitHub did not confirm the required check inventory")


def review_ci_receipt(
    repo: str, pr: int, head: str | None, fetch: Fetch, read_required: Callable[[], str]
) -> dict[str, object] | None:
    """Return only trusted green required evidence bound to the current PR and head."""
    try:
        pull, before = _open_head(fetch, pr)
        if pull.get("draft") is True or head not in (None, before):
            return None
        raw = read_required().strip()
        required = json.loads(raw)
        if not isinstance(required, list) or any(
            not isinstance(row, dict) or row.get("state") != "SUCCESS" for row in required
        ):
            return None
        runs = _complete_rows(fetch, f"commits/{before}/check-runs", "check_runs")
        if not required or any(row.get("name") == QUICK_CHECK for row in runs):
            full = [row for row in runs if row.get("name") == FULL_CHECK]
            if not full or any(type(row.get("id")) is not int for row in full):
                return None
            newest = max(full, key=lambda row: int(row["id"]))
            if (
                _object(newest.get("app")).get("slug") != "github-actions"
                or dispatched_full_state(fetch, pr) != "SUCCESS"
            ):
                return None
        if _open_head(fetch, pr)[1] != before:
            return None
    except _READ_ERRORS:
        return None
    return {"repo": repo, "pr": pr, "head": before, "state": "passed"}


def main(argv: list[str] | None = None) -> int:
    from factory_adopter import repository

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("review-note", "review-ci"))
    parser.add_argument("--pr", type=int, required=True)
    parser.add_argument("--head")
    args = parser.parse_args(argv)
    if args.command == "review-note":
        # Compatibility with older flow files; absence of a receipt is not proof.
        return 0
    if not args.head or not _HEAD.fullmatch(args.head):
        parser.error("review-ci requires the exact --head")
    repo = repository()

    def call_gh(*args: str) -> str:
        proc = subprocess.run(
            ["gh", *args], text=True, capture_output=True, check=False, timeout=60
        )
        if args[:2] == ("pr", "checks"):
            return required_check_output(proc)
        if proc.returncode:
            raise RuntimeError(proc.stderr or "GitHub did not confirm the required checks")
        return proc.stdout

    receipt = review_ci_receipt(
        repo, args.pr, args.head, lambda path: json.loads(call_gh("api", f"repos/{repo}/{path}")),
        lambda: call_gh("pr", "checks", str(args.pr), "--repo", repo, "--required", "--json", "state"),
    )
    if not receipt:
        print("Required CI is not proven green for this PR head.", file=sys.stderr)
        return 1
    print(json.dumps(receipt, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    with __import__("contextlib").suppress(ImportError):
        __import__("factory_crash").install()
    sys.exit(main())
