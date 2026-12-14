"""Never open a second PR for an issue that an open PR already targets.

``rival_pr`` is the guard the checkpoint handoff runs before it creates a PR
for an issue. An open PR counts as the issue's PR when it closes, references
or is branched for the issue (``claims``) and is not the PR for the branch being published.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from typing import Any

CLOSING = re.compile(
    r"(?i)\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?|implements|addresses|refs?)"
    r"[ \t]*:?[ \t]+#([1-9]\d*)"
)
PART_OF = re.compile(r"(?i)\bpart[ \t]+of[ \t]*:?[ \t]+#([1-9]\d*)")
BRANCH = re.compile(r"^factory/(?:work-checkpoints/issue-|\d+-)([1-9]\d*)[-/]")
ISSUE_BRANCH = re.compile(r"^issue[-/]([1-9]\d*)(?:[-/]|$)")


def _shape(pr: Mapping[str, Any]) -> dict[str, Any]:
    """A REST pull request in the field names of ``gh pr list --json``."""
    head = pr.get("head")
    return {
        "headRefName": (head.get("ref") if isinstance(head, Mapping) else None)
        or pr.get("headRefName"),
        "body": pr.get("body"),
        "title": pr.get("title"),
        "state": pr.get("state"),
    }


def claims(pr: Mapping[str, Any]) -> int | None:
    """The issue an open PR is for: its branch, else the first issue it closes or references.

    Wider than the work policy's closing rule on purpose. This guard only
    decides not to open one more PR, so a ``Refs #N`` or ``Implements #N`` PR
    (a hand-opened one on any branch) counts as the issue's PR.
    """
    shaped = _shape(pr)
    branch = BRANCH.match(str(shaped["headRefName"] or ""))
    if branch:
        return int(branch.group(1))
    found = CLOSING.search(str(shaped["body"] or "")) or CLOSING.search(str(shaped["title"] or ""))
    if found:
        return int(found.group(1))
    part = PART_OF.search(str(shaped["body"] or ""))
    return int(part.group(1)) if part else None


def whole_issue_claims(pr: Mapping[str, Any]) -> int | None:
    """The issue an open PR claims in full, for admission and eligibility.

    Unlike :func:`claims`, a ``Part of #N`` slice does not suppress the issue:
    the remaining work is real and the existing intake guard carries merged
    slices as context instead. A closing/reference line, a factory or
    checkpoint branch, or an ``issue-N-*`` hand-named branch does suppress it:
    another worker already holds a live attempt at the whole issue.

    Returns ``None`` for a closed PR. This is the one helper the dispatcher
    admission path and the PR-open guard share, so a second whole-issue PR is
    never opened by the factory.
    """
    shaped = _shape(pr)
    state = str(shaped["state"] or "open").lower()
    if state not in ("open",):
        return None
    branch = str(shaped["headRefName"] or "")
    found = BRANCH.match(branch) or ISSUE_BRANCH.match(branch)
    if found:
        return int(found.group(1))
    found = CLOSING.search(str(shaped["body"] or "")) or CLOSING.search(str(shaped["title"] or ""))
    return int(found.group(1)) if found else None



def rival_pr(
    repo: str,
    issue: int,
    branch: str,
    pages: Callable[[str], list[dict]],
) -> dict[str, Any] | None:
    """The oldest open PR for ``issue`` that is not on ``branch``, else None."""
    found = [
        pr
        for pr in pages(f"repos/{repo}/pulls?state=open")
        if str(pr.get("state") or "open").lower() == "open"
        and _shape(pr)["headRefName"] != branch
        and claims(pr) == issue
    ]
    return min(found, key=lambda pr: int(pr["number"])) if found else None


def skipped(rival: Mapping[str, Any]) -> dict[str, Any]:
    """The handoff result when an existing PR keeps the issue: the checkpoint stays saved."""
    return {
        "saved": True,
        "published": False,
        "validated": False,
        "work_pr": rival["number"],
        "detail": "open PR already targets the issue; checkpoint retained",
    }
