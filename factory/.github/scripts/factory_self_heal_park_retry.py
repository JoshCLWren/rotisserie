#!/usr/bin/env python3
"""Resolve a parked PR without ever closing it.

A park says the last worker runs at one head changed nothing. This sweep reads
that evidence again and does one of two things: releases the park for a
targeted repair when the diff is small and real, or leaves it parked and prints
an operator-facing note naming the head it judged and what a person might do.

Closing a pull request is a human decision. The factory used to close a parked
PR as a "failed attempt" and requeue its issue. One adopter PR was closed that
way, reopened by its owner because the head had never been reviewed, and closed
again ten minutes later on the same head. No heuristic is trusted with that:
``baste reopen`` un-parks and re-ages an item, and ``baste close`` is the
deliberate way to close one.

A push ends the park by itself, because a park holds only its parked heads.
The exemptions of the park itself apply: owner override or claim, an outside
agent, an active incident, a live lease.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

import factory_item_loop as loop
import factory_self_heal as heal
import factory_self_heal_rules as rules
import factory_turso_loops as turso_loops
from factory_issue_intake_guard import sliced_issue
from factory_work_policy import OWNER_RE, STAGE_LABELS
from factory_work_policy_base import linked_issue_from_pr

# A park is evidence, not a code verdict: a small real diff gets one repair.
REAL_FILE_LIMIT = 4
REAL_LINE_LIMIT = 200
GENERATED = re.compile(
    r"(?:^|/)(?:pnpm-lock\.yaml|package-lock\.json|yarn\.lock|Cargo\.lock|uv\.lock|"
    r"poetry\.lock)$|(?:^|/)(?:frontend/src/generated|native/contracts|docs/api/|"
    r"\.file-size-baseline)/"
)


def history_statement(repo: str) -> tuple[str, dict[str, Any]]:
    """Park texts and salvage retries inside the lookback."""
    return (
        "SELECT created_at, detail ->> 'pr' AS pr, detail ->> 'kind' AS kind,"
        " detail ->> 'text' AS text FROM factory_state_events"
        " WHERE repo = :repo AND event_type = 'factory_self_heal'"
        " AND detail ->> 'kind' IN (:parked, :retry)"
        " AND created_at > unixepoch() - :lookback",
        {
            "repo": repo,
            "parked": rules.LOOP_PARKED,
            "retry": rules.PARK_RETRY,
            "lookback": turso_loops.PARK_LOOKBACK_SECONDS,
        },
    )


def evidence(repo: str) -> dict[str, Any]:
    """Parks, park texts and prior salvage retries.

    Nothing here reads closure history: this sweep never closes, so a previous
    closure is not evidence it needs.
    """
    import factory_turso_core as core

    park_rows, rows = core.store().reads(
        [turso_loops.parks_statement(repo), history_statement(repo)]
    )
    texts: dict[int, str] = {}
    retries: dict[int, int] = {}
    for row in sorted(rows, key=lambda row: int(row["created_at"])):
        if not str(row["pr"] or "").isdecimal():
            continue
        pr = int(row["pr"])
        if row["kind"] == rules.LOOP_PARKED:
            texts[pr] = str(row["text"] or "")
        else:
            retries[pr] = retries.get(pr, 0) + 1
    return {
        "parks": turso_loops.parks(park_rows),
        "texts": texts,
        "retries": retries,
    }


def _number(row: Mapping[str, Any]) -> int:
    value = row.get("number")
    return value if isinstance(value, int) else 0


def _head(row: Mapping[str, Any]) -> str:
    head = row.get("head")
    return str(head.get("sha") or "") if isinstance(head, Mapping) else ""


def _branch(row: Mapping[str, Any]) -> str:
    head = row.get("head")
    return str(head.get("ref") or "") if isinstance(head, Mapping) else ""


def runtime_model(source: str, model: str) -> str:
    """The dispatcher's provider/model identifier, or "" when this source has none."""
    from factory_manual_model import ManualModelUnavailable, runtime_prefix, validate_model_syntax

    try:
        prefix = runtime_prefix(source)
        name = model if model.startswith(prefix) else f"{prefix}{model}"
        validate_model_syntax(source, name)
    except ManualModelUnavailable:
        return ""
    return name


def exempt(
    store: heal.Store, pull: Mapping[str, Any], incidents: frozenset[int], repo: str
) -> str:
    names = heal.labels(pull)
    if loop.bypassed(names) or heal.owner_authored(pull, repo):
        return "owner"
    if any(name.startswith("agent:") for name in names):
        return "outside agent"
    if _number(pull) in incidents:
        return "incident"
    return store.holder(_number(pull)) or ""


def linked_issue(pull: Mapping[str, Any]) -> int | None:
    """The issue a PR advances, using the factory's own link resolver."""
    shape = {
        "headRefName": _branch(pull),
        "body": pull.get("body"),
        "title": pull.get("title"),
    }
    return linked_issue_from_pr(shape) or sliced_issue(shape)


def issue_row(github: heal.GitHub, issue: int) -> Mapping[str, Any] | None:
    """The linked issue, or None when it cannot be read."""
    try:
        row = github.api(f"issues/{issue}")
    except Exception:  # noqa: BLE001 - an unreadable issue preserves the park
        return None
    return row if isinstance(row, Mapping) else None


def issue_state(github: heal.GitHub, issue: int) -> str | None:
    """The linked issue's state, or None when it cannot be read."""
    row = issue_row(github, issue)
    if row is None:
        return None
    return str(row.get("state") or "").lower() or None


def real_diff(github: heal.GitHub, pr: int) -> tuple[int, int] | None:
    """Count changed files and lines after dropping lockfiles and generated artifacts."""
    try:
        rows = github.api(f"pulls/{pr}/files?per_page=100")
    except Exception:  # noqa: BLE001 - an unreadable diff preserves the park
        return None
    if not isinstance(rows, list):
        return None
    if len(rows) >= 100:
        # The endpoint page is full: never call a diff this wide salvageable.
        return REAL_FILE_LIMIT + 1, 0
    files = lines = 0
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        path = str(row.get("filename") or "")
        if not path or GENERATED.search(path):
            continue
        files += 1
        additions, deletions = row.get("additions"), row.get("deletions")
        lines += additions if isinstance(additions, int) else 0
        lines += deletions if isinstance(deletions, int) else 0
    return files, lines


def classify(
    github: heal.GitHub, pull: Mapping[str, Any], retries: Mapping[int, int]
) -> dict[str, str]:
    """Describe a parked PR from evidence, never from age alone.

    A closed issue is superseded, a small real diff gets one repair, and
    anything else is a failed attempt; missing evidence preserves the PR.
    """
    pr = _number(pull)
    issue = linked_issue(pull)
    if issue is None:
        return {"kind": "preserve", "reason": "no linked issue"}
    state = issue_state(github, issue)
    if state is None:
        return {"kind": "preserve", "reason": "linked issue state unreadable"}
    if state == "closed":
        return {"kind": "superseded", "reason": "the linked issue is already closed"}
    if retries.get(pr, 0) >= 1:
        return {"kind": "failed", "reason": "a salvage retry already ran"}
    changes = real_diff(github, pr)
    if changes is None:
        return {"kind": "preserve", "reason": "changed files unreadable"}
    files, lines = changes
    reason = f"the real diff is {files} file(s) and {lines} line(s)"
    if 0 < files <= REAL_FILE_LIMIT and lines <= REAL_LINE_LIMIT:
        return {"kind": "salvage", "reason": reason}
    return {"kind": "failed", "reason": reason}


def salvage(
    github: heal.GitHub,
    store: heal.Store,
    pull: Mapping[str, Any],
    park: int,
    reason: str,
    *,
    release_park: bool = True,
) -> dict[str, Any]:
    """Release one park for the action the PR actually needs, without closing it."""
    pr, head = _number(pull), _head(pull)
    if release_park and not turso_loops.release(github.repo, pr, head, f"salvage-{park}"):
        return {"pr": pr, "status": "preserve", "reason": "park release unavailable"}
    labels = heal.labels(pull)
    changes_requested = "factory:changes-requested" in labels
    conflicted = str(pull.get("mergeStateStatus") or "").upper() == "CONFLICTING"
    labels.discard("factory:parked")
    for stage in STAGE_LABELS:
        labels.discard(stage)
    if changes_requested:
        action = "review-findings"
        labels.add("factory:changes-requested")
    elif conflicted:
        action = "merge-conflict"
        labels.add("factory:review")
        labels.add("factory:merge-conflict")
    else:
        action = "review"
        labels.add("factory:review")
    if not any(OWNER_RE.fullmatch(name) for name in labels):
        labels.add("factory:unowned")
    github.api(f"issues/{pr}/labels", "--method", "PUT", payload={"labels": sorted(labels)})
    text = (
        f"Factory park retry: {reason}. Releasing the park for a {action} worker at"
        f" the current head `{head[:12]}`. The PR stays open; a later park is left for"
        " a human to resolve."
    )
    github.api(f"issues/{pr}/comments", "--method", "POST", payload={"body": text})
    store.record(
        [heal.event(kind=rules.PARK_RETRY, pr=pr, head=head, ref=f"salvage-{park}", text=text)]
    )
    return {"kind": rules.PARK_RETRY, "pr": pr, "status": "salvaged", "action": action}


def operator_note(
    pull: Mapping[str, Any], disposition: Mapping[str, str], park_text: str = ""
) -> str:
    """What the sweep observed and what a person might do about it."""
    pr, head = _number(pull), _head(pull)
    reason = disposition.get("reason") or "the evidence did not choose a safe action"
    park = f" Park: {park_text}" if park_text else ""
    return (
        f"Parked #{pr} at `{head[:12]}` and left it open: {reason}.{park} A human"
        f" decides what happens next: close it with `baste close pr:{pr} --reason ...`,"
        f" push a fix, or re-age the park with `baste reopen pr:{pr} --yes`."
    )


def resolve_long_parks(
    github: heal.GitHub,
    store: heal.Store,
    pulls: Sequence[Mapping[str, Any]],
    budget: Any,
    *,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Classify each parked PR from evidence, then salvage it or leave it parked.

    This sweep never closes a pull request. A disposition that used to close
    now produces an operator note; the park, its head evidence and the
    ``factory:parked`` label stay until a person or a push ends them.
    """
    if not store.enabled():
        return []
    found = evidence(github.repo)
    due = []
    for pull in pulls:
        park = found["parks"].get(f"pr:{_number(pull)}")
        if park and _head(pull) in turso_loops.parked_heads(park):
            due.append((pull, park))
    if not due:
        return []
    from factory_self_heal_loops import incident_pulls

    incidents = incident_pulls(github, pulls)
    done: list[dict[str, Any]] = []
    for pull, park in due:
        pr = _number(pull)
        why = exempt(store, pull, incidents, github.repo)
        if why:
            done.append({"pr": pr, "status": why})
            continue
        disposition = classify(github, pull, found["retries"])
        if disposition["kind"] == "preserve":
            done.append({"pr": pr, "status": "preserve", "reason": disposition["reason"]})
            continue
        if disposition["kind"] != "salvage":
            done.append(
                {
                    "pr": pr,
                    "head": _head(pull),
                    "status": "parked",
                    "reason": disposition["reason"],
                    "text": operator_note(pull, disposition, found["texts"].get(pr, "")),
                }
            )
            continue
        if budget.dry_run or not budget.take():
            done.append({"pr": pr, "status": "would-salvage"})
            continue
        at = park.get("at")
        done.append(
            salvage(
                github,
                store,
                pull,
                int(at.timestamp()) if isinstance(at, datetime) else 0,
                disposition["reason"],
            )
        )
    return done
