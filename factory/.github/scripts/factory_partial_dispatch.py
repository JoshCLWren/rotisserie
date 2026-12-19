"""Adapters for reconciling partial PRs with existing verification and worker lanes."""
from __future__ import annotations

import json
import os
from collections.abc import Callable
from typing import Any

from factory_issue_acceptance import digest
from factory_partial_reconciliation import disposition, executable, history, mission, open_criteria, partial_target
from factory_self_heal import GhCli
from factory_verification_contract import SHA, plan


def _main(api: Callable[..., Any]) -> str:
    """Authoritative main revision without the store-backed verification controller.

    ``factory_verification_controller`` pulls the Turso/ledger stack into the
    trusted review bundle, which only needs this one small read. Keep the name
    and behavior identical to its helper so existing patches stay effective.
    """
    head = (api("git/ref/heads/main").get("object") or {}).get("sha", "")
    if not SHA.fullmatch(head):
        raise RuntimeError("authoritative main revision unavailable")
    return head


def verifier_prior(repo: str, number: int, body: str, api: Callable[..., Any]) -> int | None:
    """Only a full executable rubric and an actual merged slice can expand verification."""
    if not executable(body):
        return None
    declared = plan(body).get("prior_pr")
    found = history(repo, number, api, direct=declared)
    if not found.merged or found.open_prs or (declared is not None and declared not in found.merged):
        return None
    return declared or found.merged[-1]


def worker_mission(repo: str, number: int) -> str:
    """Fresh history, main and issue even for targeted or resumed assignments."""
    from factory_partial_coverage import merged_passes

    api = GhCli(repo).api
    head = _main(api)
    body = api(f"issues/{number}")["body"] or ""
    found = history(repo, number, api)
    assignment = json.loads(os.environ.get("FACTORY_ASSIGNMENT") or "{}") or {}
    failed = assignment.get("remaining_criteria") or []
    if failed and (assignment.get("number") != number or assignment.get("reconciliation_main") != head
                   or assignment.get("issue_digest") != digest(body) or not found.merged):
        raise ValueError("partial reconciliation evidence is stale; reacquire the assignment")
    if not failed and found.merged and executable(body):
        raise ValueError("current-main verification required before any implementation")
    covered: set[str] = set()
    if not failed and not found.open_prs:
        for pr in (*found.merged, *found.other_deliveries):
            covered.update(merged_passes(api, repo, pr, number, body, head))
    return mission(number, body, head, found, tuple(failed), covered=frozenset(covered))


def after_merge(pr: int, info: dict[str, str], github: Any) -> str:
    """Re-evaluate this original issue; no labels, leases, checkboxes, or closure are fabricated."""
    from factory_post_merge_closure_policy import PROTECTED_ISSUES, _issue_is_acceptance_parent, eligibility

    n = partial_target(info["branch"], info["body"])
    if n is None:
        return "no-linked-issue"
    if info["state"] != "MERGED":
        return "not-merged"
    if n in PROTECTED_ISSUES:
        return "protected-issue"
    issue = github._issue_view(n)
    if issue["state"] != "OPEN":
        return "already-closed"
    body = issue["body"] or ""
    if eligibility.is_manual_only(body) or _issue_is_acceptance_parent(issue["labels"], body):
        return "human-controlled-issue"
    if github._reopened_by_person(n, str(info.get("created") or "")) is not False:
        return "reopened-or-unknown"
    repo = github._repo_slug()
    api = GhCli(repo).api
    found = history(repo, n, api, direct=pr)
    state = disposition(body, found)
    revision = _main(api)
    if found.open_prs:
        return f"partial:{state}:issue-{n}:main-{revision}"
    try:
        remaining = ",".join(open_criteria(body)) or "verification"
    except ValueError:
        remaining = "missing-explicit-criteria"
    return f"partial:{state}:issue-{n}:main-{revision}:remaining-{remaining}"
