"""Read-only evidence and work scope for an issue with already-merged slices.

Links identify work, never prove that a criterion passed. The worker and the
post-merge sweep use the same discovery path; only trusted verification Entry
may close a partly delivered issue on the strength of new evidence.
"""
from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from factory_acceptance_criteria import Criterion, criteria
from factory_issue_acceptance import linked_issue_mode
from factory_merge_linkage import linkage
from factory_verification_contract import ContractError, plan
from factory_verification_evidence import verification_criteria


@dataclass(frozen=True)
class History:
    merged: tuple[int, ...]
    open_prs: tuple[int, ...]
    other_deliveries: tuple[int, ...] = ()


def partial_target(branch: str, body: str) -> int | None:
    issue, partial = linked_issue_mode(branch, body)
    return issue if partial and linkage(branch, body).issue is None else None


def owns_issue(number: int, branch: str, body: str) -> bool:
    return (linkage(branch, body).issue == number or partial_target(branch, body) == number
            or branch.startswith(f"factory/work-checkpoints/issue-{number}/"))


def history(repo: str, number: int, api: Callable[..., Any], *, direct: int | None = None) -> History:
    """Resolve canonical PRs from this issue's timeline, not fuzzy search/title matches."""
    numbers = {direct} if direct is not None else set()
    pages = api(f"issues/{number}/timeline?per_page=100", "--paginate", "--slurp")
    if not isinstance(pages, list) or not pages or not all(isinstance(p, list) for p in pages):
        raise ValueError("incomplete issue timeline")
    for page in pages:
        for event in page:
            if not isinstance(event, dict):
                raise ValueError("invalid timeline entry")
            if event.get("event") != "cross-referenced":
                continue
            source = (event.get("source") or {}).get("issue") or {}
            if "pull_request" not in source:
                continue
            if str(source.get("repository_url", "")).casefold() != f"https://api.github.com/repos/{repo}".casefold():
                continue
            n = source.get("number")
            if type(n) is not int or n <= 0:
                raise ValueError("invalid PR number in issue timeline")
            numbers.add(n)
    merged, opened, other = [], [], []
    for pr in sorted(numbers):
        row = api(f"pulls/{pr}")
        if not isinstance(row, Mapping) or row.get("number") != pr:
            raise ValueError("PR history unavailable")
        base = row.get("base") or {}
        if base.get("ref") != "main" or (base.get("repo") or {}).get("full_name") != repo:
            continue
        branch = str((row.get("head") or {}).get("ref") or "")
        body = str(row.get("body") or "")
        if partial_target(branch, body) == number:
            if row.get("merged") is True:
                merged.append(pr)
            elif row.get("state") == "open":
                opened.append(pr)
        elif linkage(branch, body).issue == number:
            if row.get("state") == "open":
                opened.append(pr)
            elif row.get("merged") is True:
                other.append(pr)
    # Branch-only successor PRs need not appear in the issue timeline. A
    # stale source mention in a closed issue is not an implementation owner.
    if merged:
        pages = api("pulls?state=open&base=main&per_page=100", "--paginate", "--slurp")
        if not isinstance(pages, list) or not pages or not all(isinstance(p, list) for p in pages):
            raise ValueError("incomplete open PR inventory")
        for page in pages:
            for row in page:
                pr, branch = row["number"], row["head"]["ref"]
                body = row.get("body") or ""
                if owns_issue(number, branch, body):
                    opened.append(pr)
    return History(tuple(merged), tuple(sorted(set(opened))), tuple(other))


def executable(body: str) -> bool:
    """No broader issue requirements can disappear behind a narrower verification plan."""
    try:
        plan(body)
        return criteria(body) == verification_criteria(body)
    except (ContractError, ValueError):
        return False


def open_criteria(body: str) -> dict[str, Criterion]:
    """Let only a checked criterion narrow implementation scope, never closure."""
    rubric = criteria(body)
    marker = "FACTORY_CHECKED_CRITERION "
    while marker in body:
        marker += "_"
    marked = re.sub(r"(?m)^([ \t]*(?:[-*+]|\d+[.)])[ \t]+\[[xX]\][ \t]+)",
                    lambda match: match[0] + marker, body)
    annotated = criteria(marked)
    if len(annotated) != len(rubric):
        return {f"A{i}": item for i, item in enumerate(rubric, 1)}
    return {f"A{i}": item for i, (item, marked_item) in enumerate(zip(rubric, annotated), 1)
            if marked_item.text != item.text.replace(": ", ": " + marker, 1)}


def disposition(body: str, found: History) -> str:
    if found.open_prs:
        return "continue-pr:" + ",".join(f"#{n}" for n in found.open_prs)
    if not found.merged:
        return "no-partial-delivery"
    if executable(body):
        return "verify-current-main"
    try:
        remaining = open_criteria(body)
    except ValueError:
        return "missing-explicit-criteria"
    if all(item.verify_after_merge for item in remaining.values()):
        return "verify-remaining-evidence"
    return "reconcile-unproven-criteria"


def mission(number: int, body: str, head: str, found: History, failed: tuple[str, ...] = (),
            *, covered: frozenset[str] = frozenset()) -> str:
    """No source edits for a merely unproven criterion; establish the gap first."""
    if found.open_prs:
        raise ValueError(f"existing PR owns the remaining work: {found.open_prs}")
    if not found.merged:
        return "Implement the full closure-critical acceptance contract with code and focused tests."
    rubric = criteria(body)
    selected = {f"A{i}": item.text for i, item in enumerate(rubric, 1)}
    if failed:
        if not set(failed) <= selected.keys():
            raise ValueError("verification and current issue criteria differ")
        selected = {key: selected[key] for key in failed}
    if not failed:
        selected = {key: item.text for key, item in open_criteria(body).items() if key not in covered}
    if not failed and all(item.verify_after_merge for key, item in open_criteria(body).items() if key in selected):
        return (f"Verification-only remainder on main {head}: do not start an implementation. "
                "Gather current-main and QA evidence for " + ("; ".join(selected.values()) or "the checked acceptance contract")
                + ". Report exact unavailable verification without manufacturing source changes.")
    merged = ", ".join(f"#{n}" for n in (*found.merged, *found.other_deliveries))
    return (
        f"Partial delivery reconciliation for #{number} on main {head}. Merged slices: {merged}. "
        "Do not reimplement the whole issue. Compare the cited merged diffs against current main. "
        "Record existing evidence for each candidate below. Implement only a demonstrably missing "
        "requirement; if only verification remains, verify using existing evidence, without a "
        "manufactured patch. Do not infer completion from a merge, checkbox or PR prose. "
        "Keep the original issue and its full acceptance contract intact.\n"
        + "\n".join(f"{key}: {text}" for key, text in selected.items())
    )
