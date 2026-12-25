#!/usr/bin/env python3
"""Decide whether main-push CI may reuse a merged PR's green CI evidence.

Reuse is allowed only with a verified tested-tree equivalence receipt:

- the landed commit is the merge result of exactly the pull request found
  through the commit's associated pull requests, merged into ``main``;
- reconstructing the synthetic merge of the landed commit's first parent
  (the base the PR merged into) with the PR head yields a tree identical
  to the landed tree, so every execution input in the tree, including
  ``.github/workflows/ci.yml`` itself, is byte-identical to what PR CI
  tested;
- a GitHub Actions check suite for the PR head was created against that
  exact base, and every required check in it completed successfully.

Anything else fails closed: direct pushes, changed trees, missing, red,
partial, or stale checks, an unknown base, a moved base, or any API or
git error all run the full main CI. This script never fails the workflow;
it only writes ``reuse=true|false`` to ``$GITHUB_OUTPUT``.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

REQUIRED_CHECKS = (
    "Python 3.14",
    "Factory runtime 0",
    "Factory runtime 1",
    "Model trailer provenance",
)


@dataclass
class Receipt:
    """Facts gathered for one candidate pull request."""

    pr_number: int
    merged: bool
    base_ref: str
    merge_commit_sha: str
    head_sha: str
    suite_base_sha: str | None = None
    suite_head_sha: str | None = None
    checks: dict[str, str] = field(default_factory=dict)
    reconstructed_tree: str | None = None


def evaluate(
    receipt: Receipt, *, landed_sha: str, landed_tree: str, landed_parent: str
) -> tuple[bool, str]:
    """Pure fail-closed decision over one receipt."""
    if not receipt.merged:
        return False, "pull request is not merged"
    if receipt.base_ref != "main":
        return False, f"pull request merged into {receipt.base_ref!r}, not main"
    if receipt.merge_commit_sha != landed_sha:
        return False, "landed commit is not this pull request's merge result"
    if receipt.suite_base_sha != landed_parent:
        return False, "green check suite was not created against the landed base"
    if receipt.suite_head_sha != receipt.head_sha:
        return False, "check suite head does not match the pull request head"
    for name in REQUIRED_CHECKS:
        conclusion = receipt.checks.get(name)
        if conclusion != "success":
            return False, f"required check {name!r} is {conclusion or 'missing'}"
    if receipt.reconstructed_tree != landed_tree:
        return False, "reconstructed tested tree differs from the landed tree"
    return True, "tested tree, base, head, and required checks all verified"


def _git(*args: str) -> str:
    out = subprocess.run(["git", *args], text=True, capture_output=True, check=False)
    if out.returncode:
        raise RuntimeError(f"git {' '.join(args)} failed: {out.stderr.strip()}")
    return out.stdout.strip()


def _api(path: str, token: str) -> Any:
    request = urllib.request.Request(
        f"https://api.github.com{path}",
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def _check_minutes(runs: list[dict[str, Any]]) -> float:
    total = 0.0
    for run in runs:
        started, completed = run.get("started_at"), run.get("completed_at")
        if started and completed:
            delta = datetime.fromisoformat(completed) - datetime.fromisoformat(started)
            total += delta.total_seconds() / 60
    return total


def _receipt(
    repo: str, token: str, pr: dict[str, Any], landed_parent: str
) -> tuple[Receipt, float]:
    receipt = Receipt(
        pr_number=int(pr["number"]),
        merged=bool(pr.get("merged_at")),
        base_ref=str(pr["base"]["ref"]),
        merge_commit_sha=str(pr.get("merge_commit_sha") or ""),
        head_sha=str(pr["head"]["sha"]),
    )
    minutes = 0.0
    suites = _api(f"/repos/{repo}/commits/{receipt.head_sha}/check-suites?per_page=100", token)
    for suite in suites.get("check_suites", []):
        if suite.get("app", {}).get("slug") != "github-actions":
            continue
        if suite.get("head_sha") != receipt.head_sha:
            continue
        # Other workflows on the same head leave startup-failure suites;
        # only a successful suite can supply the receipt, and it must
        # never be overwritten by a later non-success suite.
        if suite.get("conclusion") != "success":
            continue
        # Check suites carry no pull-request link in this repository, so
        # derive the base the suite tested against as the main tip at the
        # moment the suite was created. Only an exact match with the
        # landed parent proves CI tested this base; anything else, or a
        # missing timestamp, fails closed in evaluate().
        created = suite.get("created_at")
        if not created:
            continue
        tip = _api(f"/repos/{repo}/commits?sha=main&until={created}&per_page=1", token)
        if not tip or tip[0].get("sha") != landed_parent:
            continue
        receipt.suite_base_sha = landed_parent
        receipt.suite_head_sha = receipt.head_sha
        runs = _api(f"/repos/{repo}/check-suites/{suite['id']}/check-runs?per_page=100", token)
        latest: dict[str, dict[str, Any]] = {}
        for run in runs.get("check_runs", []):
            name = str(run["name"])
            if name not in latest or run["id"] > latest[name]["id"]:
                latest[name] = run
        receipt.checks = {
            name: str(run.get("conclusion") or run.get("status") or "")
            for name, run in latest.items()
        }
        minutes = _check_minutes([latest[name] for name in REQUIRED_CHECKS if name in latest])
    if receipt.suite_base_sha is not None:
        _git("fetch", "--no-tags", "origin", f"pull/{receipt.pr_number}/head")
        merged = _git("merge-tree", "--write-tree", landed_parent, receipt.head_sha)
        receipt.reconstructed_tree = merged.splitlines()[0].strip()
    return receipt, minutes


def main() -> int:
    reuse, reason, minutes = False, "no verified receipt", 0.0
    try:
        repo = os.environ["GITHUB_REPOSITORY"]
        token = os.environ["GITHUB_TOKEN"]
        landed_sha = os.environ["GITHUB_SHA"]
        landed_tree = _git("rev-parse", f"{landed_sha}^{{tree}}")
        parents = _git("rev-list", "--parents", "-n", "1", landed_sha).split()[1:]
        if not parents:
            reason = "landed commit has no parent base"
        else:
            landed_parent = parents[0]
            prs = _api(f"/repos/{repo}/commits/{landed_sha}/pulls", token)
            if not prs:
                reason = "no pull request is associated with the landed commit"
            for pr in prs:
                receipt, saved = _receipt(repo, token, pr, landed_parent)
                ok, why = evaluate(
                    receipt,
                    landed_sha=landed_sha,
                    landed_tree=landed_tree,
                    landed_parent=landed_parent,
                )
                print(f"PR #{receipt.pr_number}: {'reuse' if ok else 'full CI'}: {why}")
                if ok:
                    reuse, reason, minutes = True, why, saved
                    break
                reason = why
    except Exception as error:  # fail closed, never fail the workflow
        reason = f"equivalence check unavailable: {error}"
    print(f"tested-tree equivalence: reuse={str(reuse).lower()} ({reason})")
    if reuse:
        print(f"runner minutes reused from PR CI: about {minutes:.1f}")
    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with open(output, "a", encoding="utf-8") as handle:
            handle.write(f"reuse={str(reuse).lower()}\n")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(f"Tested-tree equivalence: reuse={str(reuse).lower()} ({reason}).\n")
            if reuse:
                handle.write(f"Runner minutes reused from PR CI: about {minutes:.1f}.\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
