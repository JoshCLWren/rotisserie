#!/usr/bin/env python3
"""Duplicate PRs resolve themselves: one PR advances, the others are closed.

Two or more open PRs that claim the same issue are one too many. The keeper is
chosen by ``factory_duplicate_pr_selection``: an actively leased PR wins, else
the most recently updated one. Every other PR is commented on first and then
closed as **superseded by #kept**; its branch stays, so nothing is silently
deleted. Before closing, the sweep lists the files only that PR changed and
leaves the same list on the kept PR as trusted repair context
(``factory_duplicate_context``). The issue also gets one deduplicated comment so
an operator can see why two PRs became one.

Only PRs that claim the whole issue are considered: a ``Part of #N`` slice or a
checkpoint branch never is. A duplicate held by a worker (a factory owner label)
or an outside agent (``agent:*``) is never closed; the sweep closes every
unheld duplicate and waits for the held one to be released. The store event
comes last, so a failed pass is finished by the next one, and a PR the factory
closed once and someone reopened stays open.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

import factory_duplicate_context as duplicate_context
import factory_duplicate_pr_selection as selection_policy
import factory_self_heal as heal
import factory_self_heal_rules as rules
from factory_issue_intake_guard import CHECKPOINT_BRANCH_RE, PART_OF_RE
from factory_work_policy_base import linked_issue_from_pr, owner_of

MAX_GROUPS = 2
MAX_FILES = 40


def _head(row: Mapping[str, Any]) -> str:
    head = row.get("head")
    return str(head.get("sha") or "") if isinstance(head, Mapping) else ""


def held(row: Mapping[str, Any]) -> str:
    names = heal.labels(row)
    agents = sorted(name for name in names if name.startswith("agent:"))
    if agents:
        return f"outside agent {agents[0]}"
    owner = owner_of(names)
    return f"worker {owner}" if owner not in (None, "factory:unowned") else ""


def keeper(rows: Sequence[Mapping[str, Any]], issue: int) -> tuple[int, str]:
    """The PR to keep and why, from the shared duplicate selection rule."""
    chosen = selection_policy.select(rows, issue)
    return chosen.picked, chosen.reason


def files(github: heal.GitHub, number: int) -> list[str]:
    rows = github.api(f"pulls/{number}/files?per_page=100")
    return [str(row.get("filename")) for row in rows if isinstance(row, Mapping)] if isinstance(
        rows, list
    ) else []


def closed_before(repo: str) -> set[int]:
    """PRs the factory already closed as duplicates; a reopened one stays open."""
    import factory_turso_core as core

    rows = core.store().reads(
        [(
            "SELECT detail ->> 'pr' AS pr FROM factory_state_events WHERE repo = :repo"
            " AND event_type = 'factory_self_heal' AND detail ->> 'kind' = :kind",
            {"repo": repo, "kind": rules.DUPLICATE_CLOSED},
        )]
    )[0]
    return {int(row["pr"]) for row in rows if str(row["pr"] or "").isdecimal()}


def claims_whole(row: Mapping[str, Any], issue: int) -> bool:
    """The PR claims the whole issue: never a ``Part of`` slice or a checkpoint branch."""
    branch = str((row.get("head") or {}).get("ref") or "")
    if PART_OF_RE.search(str(row.get("body") or "")) or CHECKPOINT_BRANCH_RE.match(branch):
        return False
    shaped = {"headRefName": branch, "body": row.get("body"), "title": row.get("title")}
    return linked_issue_from_pr(shaped) == issue


def close_duplicate(
    github: heal.GitHub, store: heal.Store, issue: int, kept: int, why: str,
    pull: Mapping[str, Any], kept_files: set[str],
) -> dict[str, Any]:
    """Comment first, then close as superseded; the branch stays and the step repeats safely."""
    number, head = int(pull["number"]), _head(pull)
    branch = (pull.get("head") or {}).get("ref") or ""
    extra = [path for path in files(github, number) if path not in kept_files]
    listed = ", ".join(f"`{path}`" for path in extra[:MAX_FILES]) or "none"
    more = f" and {len(extra) - MAX_FILES} more" if len(extra) > MAX_FILES else ""
    text = (
        f"Closed #{number} as a superseded duplicate: #{kept} is the live attempt for issue"
        f" #{issue} and stays ({why}). Files this PR changed that #{kept} does not:"
        f" {listed}{more}. The branch `{branch}` stays. Reopen this PR to undo."
    )
    ref = f"dup-{kept}-{number}"
    if not any(
        row["kind"] == rules.DUPLICATE_CLOSED and row["ref"] == ref
        for row in rules.heals(github.comments(number), pr=number)
    ):
        body = rules.comment_body(
            kind=rules.DUPLICATE_CLOSED, pr=number, head=head, ref=ref, text=text
        )
        github.api(f"issues/{number}/comments", "--method", "POST", payload={"body": body})
    marker = duplicate_context.marker(kept, number)
    if not any(marker in str(row.get("body") or "") for row in github.comments(kept)):
        context = (
            f"{marker}\n\n{duplicate_context.HEADLINE} #{number} was closed as a superseded"
            f" duplicate of this PR (issue #{issue}). It changed files this PR does not:"
            f" {listed}{more}. The next repair reads them from branch `{branch}` and ports what"
            " this PR needs."
        )
        github.api(f"issues/{kept}/comments", "--method", "POST", payload={"body": context})
    issue_marker = duplicate_context.issue_marker(issue, kept, number)
    if not any(issue_marker in str(row.get("body") or "") for row in github.comments(issue)):
        issue_text = (
            f"{issue_marker}\n\n{duplicate_context.HEADLINE} #{number} was closed as a"
            f" superseded duplicate of #{kept}, the live PR for this issue ({why}). The branch"
            f" `{branch}` stays; reopen the PR to undo."
        )
        github.api(
            f"issues/{issue}/comments", "--method", "POST", payload={"body": issue_text}
        )
    github.api(f"pulls/{number}", "--method", "PATCH", payload={"state": "closed"})
    store.record(
        [heal.event(kind=rules.DUPLICATE_CLOSED, pr=number, head=head, ref=ref, text=text,
                    kept=kept, issue=issue, files=extra[:MAX_FILES])]
    )
    return {"kind": rules.DUPLICATE_CLOSED, "pr": number, "kept": kept, "issue": issue,
            "files": extra, "text": text, "action": "closed superseded duplicate"}


def resolve_duplicates(
    github: heal.GitHub,
    store: heal.Store,
    pulls: Sequence[Mapping[str, Any]],
    budget: Any,
) -> list[dict[str, Any]]:
    """Keep one open PR per issue; comment on and close every unheld duplicate."""
    import factory_state_labels as state

    if not store.enabled():
        return []
    by_number = {int(row["number"]): row for row in pulls if row.get("number")}
    groups = state.duplicate_groups([{**row, "headRefName": (row.get("head") or {}).get("ref")}
                                     for row in pulls])
    if not groups:
        return []
    skip = closed_before(github.repo)
    done: list[dict[str, Any]] = []
    resolved = 0
    for issue, numbers in sorted(groups.items()):
        rows = [
            by_number[number] for number in numbers
            if number not in skip and claims_whole(by_number[number], issue)
        ]
        if len(rows) < 2:
            continue
        kept, why = keeper(rows, issue)
        holders = {int(row["number"]): held(row) for row in rows if int(row["number"]) != kept}
        if not any(not reason for reason in holders.values()):
            done.extend(
                {"issue": issue, "pr": number, "kept": kept,
                 "status": "waiting for release", "held": reason}
                for number, reason in holders.items()
            )
            continue
        if resolved >= MAX_GROUPS or budget.dry_run or not budget.take():
            done.append({"issue": issue, "status": "would-resolve", "prs": numbers,
                         "kept": kept})
            continue
        resolved += 1
        kept_files = set(files(github, kept))
        for row in rows:
            number = int(row["number"])
            if number == kept:
                continue
            holder = holders[number]
            if holder:
                done.append({"issue": issue, "pr": number, "kept": kept,
                             "status": "waiting for release", "held": holder})
                continue
            done.append(close_duplicate(github, store, issue, kept, why, row, kept_files))
    return done
