#!/usr/bin/env python3
"""Issue-intake holds on the dispatcher's pool pass, and the context an implement run gets.

* An issue with an open PR that delivers part of it (a ``Part of #N.`` line or a
  ``factory/work-checkpoints/issue-N/`` branch) gets no new implement run. A
  closing PR already suppresses its issue (``pr_suppresses_issue_candidate``).
  Merged slices do not hold the issue: the remaining work is real, so the
  implement run gets the merged PRs as context instead.
* An issue whose deliverable must land on a dedicated branch (a
  ``<!-- factory:dedicated-branch:BRANCH -->`` marker or a
  ``factory:dedicated-branch`` label) gets no ordinary implement run. The
  branch's own automation owns the PR, so an ordinary work-checkpoint PR would
  only be rejected by its scope gate.
* An issue whose body is over ``BODY_LIMIT`` characters, or that carries an
  epic, umbrella or tracking label, is not one task. The factory posts one
  comment and labels it ``factory:needs-split``; the self-heal sweep then splits
  it into child issues on its own (``factory_self_heal_split``). The owner undoes
  a split by closing the children.

An owner ``factory:override`` label, a claim or a targeted run is never held.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from factory_partial_reconciliation import partial_target

BODY_LIMIT = 16_000
BODY_LIMIT_SETTING = "FACTORY_ISSUE_BODY_LIMIT"
SPLIT_LABELS = frozenset({"epic", "umbrella", "tracking"})
NEEDS_SPLIT = "factory:needs-split"
NEEDS_SPLIT_DEFINITION = ("d93f0b", "Too large for one factory task; the factory splits it")
BYPASS = frozenset({"factory:override", "factory:claimed"})
DEDICATED_BRANCH_LABEL = "factory:dedicated-branch"
DEDICATED_BRANCH_RE = re.compile(
    r"<!--\s*factory:dedicated-branch(?::\s*(?P<branch>[A-Za-z0-9._/-]+))?\s*-->"
)
MARKER = "factory-split-request-v1"
_ASKED: set[int] = set()
CHECKPOINT_BRANCH_RE = re.compile(r"^factory/work-checkpoints/issue-(?P<issue>\d+)/")
# Shared with factory_self_heal_duplicates: a partial slice is never a duplicate.
PART_OF_RE = re.compile(r"(?im)^[ \t]*part[ \t]+of[ \t]+#(?P<issue>\d+)\b")


def _labels(item: Mapping[str, Any]) -> set[str]:
    found = set()
    for label in item.get("labels") or []:
        name = label.get("name") if isinstance(label, Mapping) else label
        if isinstance(name, str):
            found.add(name)
    return found


def body_limit() -> int:
    try:
        from factory_settings import integer
    except ImportError:
        return BODY_LIMIT
    return integer(BODY_LIMIT_SETTING, BODY_LIMIT)


def sliced_issue(pr: Mapping[str, Any]) -> int | None:
    """The issue an open PR delivers only part of, if any."""
    branch = CHECKPOINT_BRANCH_RE.match(str(pr.get("headRefName") or ""))
    if branch:
        return int(branch["issue"])
    return partial_target(str(pr.get("headRefName") or ""), str(pr.get("body") or ""))


def open_slice_issues(prs: Iterable[Mapping[str, Any]]) -> set[int]:
    return {
        issue
        for pr in prs
        if str(pr.get("state") or "OPEN").upper() == "OPEN"
        and (issue := sliced_issue(pr)) is not None
    }


def split_reason(issue: Mapping[str, Any], limit: int | None = None) -> str | None:
    """Why this issue is not one implement task, or None."""
    labels = {label.lower() for label in _labels(issue)}
    tagged = sorted(labels & SPLIT_LABELS)
    if tagged:
        return f"it is labeled {tagged[0]}"
    size = len(str(issue.get("body") or ""))
    cap = body_limit() if limit is None else limit
    if size > cap:
        return f"its body is {size:,} characters, over the {cap:,}-character limit"
    return None


def dedicated_branch(issue: Mapping[str, Any]) -> str | None:
    """The branch this issue's deliverable must land on, or None.

    The marker may name the branch; a bare ``factory:dedicated-branch`` label
    holds the issue without naming one. Ordinary implementation must not open a
    work-checkpoint PR that the branch's own automation can never accept.
    """
    match = DEDICATED_BRANCH_RE.search(str(issue.get("body") or ""))
    if match:
        return match.group("branch") or DEDICATED_BRANCH_LABEL
    if DEDICATED_BRANCH_LABEL in _labels(issue):
        return DEDICATED_BRANCH_LABEL
    return None


def held(issue: Mapping[str, Any], open_slices: set[int], *, limit: int | None = None) -> bool:
    if BYPASS & _labels(issue):
        return False
    return (
        int(issue["number"]) in open_slices
        or split_reason(issue, limit) is not None
        or dedicated_branch(issue) is not None
    )


def split_comment(number: int, reason: str) -> str:
    return (
        f"<!-- {MARKER}:issue-{number} -->\n\n"
        f"**Factory intake:** issue #{number} needs a split before the factory takes it: "
        f"{reason}. The factory does not dispatch it as one task. It sends one split run to"
        " the model with the best track record, creates the child issues from the validated"
        " plan, and tracks this issue through them. Close the children to undo the split. Add"
        " `factory:override` to send it as one task anyway."
    )


def request_splits(
    issues: Iterable[Mapping[str, Any]],
    write: Callable[[str, object], object],
    *,
    limit: int | None = None,
    budget: int = 3,
    read: Callable[[str], object] | None = None,
) -> list[int]:
    """Comment and label each oversized issue once; the label records that it was asked.

    Only issues the pool would otherwise dispatch qualify: never a manual-only,
    owned, blocked or non-factory issue. ``_ASKED`` keeps one dispatcher job,
    which runs the pool pass once per worker, from asking twice. ``read`` gets
    the issue's live labels, because passes that start from one stale listing
    must not each ask again.
    """
    from factory_work_policy_candidates import issue_is_static_candidate

    asked: list[int] = []
    for issue in issues:
        labels = _labels(issue)
        if NEEDS_SPLIT in labels and (BYPASS & labels or split_reason(issue, limit) is None):
            write(f"issues/{int(issue['number'])}/labels/{NEEDS_SPLIT.replace(':', '%3A')}", None)
            continue
        if len(asked) >= budget or NEEDS_SPLIT in labels or BYPASS & labels:
            continue
        if int(issue["number"]) in _ASKED or not issue_is_static_candidate(dict(issue), set()):
            continue
        reason = split_reason(issue, limit)
        if reason is None:
            continue
        number = int(issue["number"])
        live = read(f"issues/{number}") if read is not None else None
        if isinstance(live, Mapping) and NEEDS_SPLIT in _labels(live):
            _ASKED.add(number)
            continue
        color, description = NEEDS_SPLIT_DEFINITION
        try:
            write("labels", {"name": NEEDS_SPLIT, "color": color, "description": description})
        except RuntimeError, OSError, subprocess.SubprocessError, ValueError:
            pass
        write(f"issues/{number}/labels", {"labels": [NEEDS_SPLIT]})
        _ASKED.add(number)
        write(f"issues/{number}/comments", {"body": split_comment(number, reason)})
        asked.append(number)
    return asked


def request_splits_gh(issues: Iterable[Mapping[str, Any]], repo: str) -> list[int]:
    """``request_splits`` over the gh CLI (the dispatcher's workflow token); never raises."""

    def write(path: str, payload: object) -> object:
        proc = subprocess.run(
            ["gh", "api", f"repos/{repo}/{path}", "--method", "POST", "--input", "-"],
            input=json.dumps(payload), capture_output=True, text=True, timeout=60, check=False,
        )
        if proc.returncode:
            raise RuntimeError((proc.stderr or proc.stdout).strip() or "gh api failed")
        return proc.stdout

    def read(path: str) -> object:
        proc = subprocess.run(
            ["gh", "api", f"repos/{repo}/{path}"],
            capture_output=True, text=True, timeout=60, check=False,
        )
        if proc.returncode:
            raise RuntimeError((proc.stderr or proc.stdout).strip() or "gh api failed")
        return json.loads(proc.stdout or "null")

    try:
        return request_splits(issues, write, read=read)
    except (RuntimeError, OSError, subprocess.SubprocessError, ValueError) as exc:
        print(f"[factory-controller] split request deferred: {exc}", file=sys.stderr)
        return []


def merged_context(number: int, merged: Iterable[Mapping[str, Any]]) -> str:
    """One prompt line naming the merged PRs that already delivered part of the issue."""
    rows = [
        pr
        for pr in merged
        if partial_target(str(pr.get("headRefName") or ""), str(pr.get("body") or "")) == number
    ]
    if not rows:
        return ""
    names = ", ".join(f"#{pr['number']} ({str(pr.get('title') or '')[:80]})" for pr in rows[:10])
    return (
        f" Merged PRs already delivered part of issue #{number}: {names}. Read their diffs first"
        " and implement only what remains; do not redo or revert that work."
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["merged-context", "issue-mission"])
    parser.add_argument("issue", type=int)
    parser.add_argument("--repo", required=True)
    args = parser.parse_args(argv)
    if args.command == "issue-mission":
        from factory_partial_dispatch import worker_mission

        sys.stdout.write(worker_mission(args.repo, args.issue) + _memory())
    else:
        sys.stdout.write(_merged(args.issue, args.repo) + _memory())
    return 0


def _memory() -> str:
    try:
        from factory_memory import prompt_context
    except ImportError:
        return ""
    return prompt_context()


def _merged(issue: int, repo: str) -> str:
    proc = subprocess.run(
        [
            "gh",
            "pr",
            "list",
            "--repo",
            repo,
            "--state",
            "merged",
            "--limit",
            "20",
            "--search",
            f'"Part of #{issue}" in:body',
            "--json",
            "number,title,body",
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if proc.returncode:
        return ""
    try:
        rows = json.loads(proc.stdout or "[]")
    except ValueError:
        return ""
    return merged_context(issue, rows if isinstance(rows, list) else [])

if __name__ == "__main__":
    with __import__("contextlib").suppress(ImportError):
        __import__("factory_crash").install()
    raise SystemExit(main())
