#!/usr/bin/env python3
"""Park only an unheld, live rival supported by the shared scope/implementation comparison.

An issue link is a discovery hint, not grounds to park. The sweep never closes
a PR. For a current-commit duplicate it leaves a trusted record and keeper context.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

import factory_duplicate_context as duplicate_context
import factory_duplicate_reconciliation as reconciliation
import factory_self_heal as heal
import factory_self_heal_rules as rules
from factory_work_policy_base import owner_of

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
    if "factory:claimed" in names:
        return "claimed"
    owner = owner_of(names)
    return f"worker {owner}" if owner not in (None, "factory:unowned") else ""


def files(github: heal.GitHub, number: int) -> list[str]:
    rows = github.api(f"pulls/{number}/files?per_page=100")
    return [str(row.get("filename")) for row in rows if isinstance(row, Mapping)] if isinstance(
        rows, list
    ) else []


def handled_before(repo: str) -> set[tuple[int, str, str]]:
    """PRs the factory already closed or parked as duplicates; each is handled once."""
    import factory_turso_core as core

    rows = core.store().reads(
        [(
            "SELECT detail ->> 'pr' AS pr, detail ->> 'head' AS head, detail ->> 'ref' AS ref"
            " FROM factory_state_events WHERE repo = :repo"
            " AND event_type = 'factory_self_heal' AND detail ->> 'kind' IN (:closed, :parked)",
            {
                "repo": repo,
                "closed": rules.DUPLICATE_CLOSED,
                "parked": rules.DUPLICATE_PARKED,
            },
        )]
    )[0]
    return {(int(row["pr"]), str(row["head"]), str(row["ref"])) for row in rows
            if str(row["pr"] or "").isdecimal()}


def park_duplicate(
    github: heal.GitHub, store: heal.Store, issue: int, kept: int, why: str,
    pull: Mapping[str, Any], kept_files: set[str], kept_head: str,
) -> dict[str, Any]:
    """Comment, label and record a superseded duplicate; a person decides whether to close it."""
    import factory_state_labels as state

    number, head = int(pull["number"]), _head(pull)
    branch = (pull.get("head") or {}).get("ref") or ""
    extra = [path for path in files(github, number) if path not in kept_files]
    listed = ", ".join(f"`{path}`" for path in extra[:MAX_FILES]) or "none"
    more = f" and {len(extra) - MAX_FILES} more" if len(extra) > MAX_FILES else ""
    text = (
        f"Parked #{number} as a superseded duplicate: #{kept} is the live attempt for issue"
        f" #{issue} and stays ({why}). Files this PR changed that #{kept} does not:"
        f" {listed}{more}. The branch `{branch}` stays and the PR is not closed: a person"
        " decides. Close it with `baste close` if it is redundant, or push a new head to"
        " continue."
    )
    ref = f"dup-{kept}-{number}-{kept_head[:12]}-{head[:12]}"
    handled = {
        row["kind"] for row in rules.heals(github.comments(number), pr=number)
        if row["ref"] == ref
    }
    if not handled & {rules.DUPLICATE_CLOSED, rules.DUPLICATE_PARKED}:
        body = rules.comment_body(
            kind=rules.DUPLICATE_PARKED, pr=number, head=head, ref=ref, text=text
        )
        github.api(f"issues/{number}/comments", "--method", "POST", payload={"body": body})
    marker = duplicate_context.marker(kept, number)
    if not any(marker in str(row.get("body") or "") for row in github.comments(kept)):
        context = (
            f"{marker}\n\n{duplicate_context.HEADLINE} #{number} was parked as a superseded"
            f" duplicate of this PR (issue #{issue}) and left open for a person to close. It"
            f" changed files this PR does not: {listed}{more}. The next repair reads them"
            f" from branch `{branch}` and ports what this PR needs."
        )
        github.api(f"issues/{kept}/comments", "--method", "POST", payload={"body": context})
    issue_marker = duplicate_context.issue_marker(issue, kept, number)
    if not any(issue_marker in str(row.get("body") or "") for row in github.comments(issue)):
        issue_text = (
            f"{issue_marker}\n\n{duplicate_context.HEADLINE} #{number} was parked as a"
            f" superseded duplicate of #{kept}, the live PR for this issue ({why}). The branch"
            f" `{branch}` stays; close the PR if it is redundant."
        )
        github.api(
            f"issues/{issue}/comments", "--method", "POST", payload={"body": issue_text}
        )
    if state.DUPLICATE not in heal.labels(pull):
        github.api(
            f"issues/{number}/labels",
            "--method",
            "POST",
            payload={"labels": [state.DUPLICATE]},
        )
    store.record(
        [heal.event(kind=rules.DUPLICATE_PARKED, pr=number, head=head, ref=ref, text=text,
                    kept=kept, issue=issue, files=extra[:MAX_FILES])]
    )
    return {"kind": rules.DUPLICATE_PARKED, "pr": number, "head": head, "kept": kept,
            "issue": issue, "files": extra, "text": text, "action": "parked superseded duplicate"}


def resolve_duplicates(
    github: heal.GitHub,
    store: heal.Store,
    pulls: Sequence[Mapping[str, Any]],
    budget: Any,
) -> list[dict[str, Any]]:
    """Park evidence-backed rivals only, respecting live heads, claims and the action budget."""
    import factory_state_labels as state

    if not store.enabled():
        return []
    by_number = {int(row["number"]): row for row in pulls if row.get("number")}
    rivals = reconciliation.decisions(pulls, state.duplicate_groups(pulls), github.api)
    if not rivals:
        return []
    skip = handled_before(github.repo)
    done: list[dict[str, Any]] = []
    for number, rival in sorted(rivals.items()):
        kept, issue = rival.keeper, rival.issue
        loser, winner = by_number[number], by_number[kept]
        ref = f"dup-{kept}-{number}-{_head(winner)[:12]}-{_head(loser)[:12]}"
        if (number, _head(loser), ref) in skip:
            continue
        holder = held(loser) or store.holder(number)
        if holder:
            done.append({"issue": issue, "pr": number, "kept": kept,
                         "status": "waiting for release", "held": holder})
            continue
        if budget.dry_run or sum("action" in row for row in done) >= MAX_GROUPS:
            done.append({"issue": issue, "pr": number, "kept": kept, "status": "would-park"})
            continue
        # A changed head, target, scope or new lease invalidates this snapshot.
        fresh = [github.api(f"pulls/{n}") for n in (number, kept)]
        if not all(isinstance(live, Mapping) and live.get("state") == "open"
                   and _head(live) == _head(old)
                   and reconciliation.revision(live, "base") == reconciliation.revision(old, "base")
                   and live.get("body") == old.get("body")
                   for live, old in zip(fresh, (loser, winner), strict=True)):
            continue
        if held(fresh[0]) or store.holder(number):
            continue
        if not budget.take():
            break
        done.append(park_duplicate(github, store, issue, kept, rival.reason,
                                   fresh[0], set(files(github, kept)), _head(winner)))
    return done
