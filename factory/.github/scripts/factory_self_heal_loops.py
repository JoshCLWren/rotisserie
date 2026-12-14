#!/usr/bin/env python3
"""Dispose of looping PRs: the self-heal sweep's circuit breaker (``factory_item_loop``).

A loop is no longer parked by default. The sweep gathers the linked issue state,
the real diff size, prior repairs and whether the issue can be split, then asks
Jev for one bounded action: repair with a different action/model, close as
superseded, close and requeue/split, or split. The chosen action runs
immediately, so the item does not wait for the owner.

A park is the last resort, used only when Jev and the evidence cannot choose a
safe action. It is still a ``loop-parked`` store event naming the head and stage,
then one trusted comment. The dispatcher sends no worker while that head is
unchanged, whatever the stage; an owner's targeted run, ``factory:override`` or
claim still reaches it, and a new head releases the hold. An active incident's
PRs are never parked: owner-directed work is not throttled. ``factory:parked``
shows the hold while it is in effect; the same pass removes it once it ends.
"""

from __future__ import annotations

import subprocess
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

import factory_crash
import factory_incident as incident
import factory_item_loop as loop
import factory_loop_disposition as disposition
import factory_self_heal as heal
import factory_self_heal_park_retry as retry
import factory_self_heal_rules as rules
import factory_state_labels as state
from factory_self_heal_split import splittable
from factory_turso_loops import park_ref, parked_heads
from factory_work_policy_base import stage_of


def _number(row: Mapping[str, Any]) -> int:
    value = row.get("number")
    return value if isinstance(value, int) else 0


def _head(row: Mapping[str, Any]) -> str:
    head = row.get("head")
    return str(head.get("sha") or "") if isinstance(head, Mapping) else ""


def incident_pulls(github: heal.GitHub, pulls: Sequence[Mapping[str, Any]]) -> frozenset[int]:
    """Open PRs of an active incident; an unreadable incident issue counts as active."""
    declared = incident.declared()
    issues: list[Mapping[str, Any]] = []
    for number in declared:
        try:
            row = github.api(f"issues/{number}")
        except RuntimeError, ValueError, OSError, subprocess.TimeoutExpired:
            row = {"number": number, "labels": [incident.LABEL]}
        if isinstance(row, Mapping):
            issues.append({**row, "number": number})
    return incident.incident_prs(pulls, incident.active(issues, declared))


def park_text(found: loop.Loop, title: str) -> str:
    name = f"{title} (#{found.number})" if title else f"#{found.number}"
    return (
        f"Parked {name}: {found.text()} Jev and the evidence could not choose a safe"
        " action, so the next sweep retries. An owner `factory:override` label keeps it open."
    )


def park_loops(
    github: heal.GitHub,
    store: heal.Store,
    pulls: Sequence[Mapping[str, Any]],
    budget: Any,
    *,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Park each looping open PR once per head."""
    if not store.enabled():
        return []
    threshold, window = loop.limits()
    runs, parks = store.loop_evidence(loop.evidence_seconds(window))
    by_target = {f"pr:{_number(row)}": row for row in pulls if _number(row)}
    # A park is evidence for the exact head it judged. Once the head moved, a
    # run that names no head may have run on either side of the push, so it is
    # not evidence about the new head: four failures at the old head must not
    # close a head that never ran (#6726).
    for target, park in parks.items():
        row = by_target.get(target)
        head = _head(row) if row is not None else ""
        held = parked_heads(park)
        # An empty held set is a released park: it no longer judges a head.
        if head and held and head not in held:
            runs[target] = [run for run in runs.get(target, []) if run.head]
    found = loop.find(
        runs,
        now=now or datetime.now(UTC),
        open_items={target: heal.labels(row) for target, row in by_target.items()},
        current_heads={target: _head(row) for target, row in by_target.items()},
        parked_at={target: park["at"] for target, park in parks.items()},
        threshold=threshold,
        window_seconds=window,
    )
    exempt = incident_pulls(github, pulls) if found else frozenset()
    done: list[dict[str, Any]] = []
    due: list[tuple[loop.Loop, Mapping[str, Any], set[str], str, str, Any]] = []
    for item in found:
        with factory_crash.item_failure(f"self-heal park #{item.number}"):
            pull = by_target[item.target]
            names = heal.labels(pull)
            if item.number in exempt:
                done.append({"pr": item.number, "status": "incident", "text": item.text()})
                continue
            if loop.bypassed(names) or heal.owner_authored(pull, github.repo):
                done.append({"pr": item.number, "status": "owner", "text": item.text()})
                continue
            if any(name.startswith("agent:") for name in names):
                done.append({"pr": item.number, "status": "outside agent", "text": item.text()})
                continue
            head = _head(pull)
            stage = stage_of(names) or "factory:review"
            park = parks.get(item.target)
            if park and head in parked_heads(park):
                continue
            due.append((item, pull, names, head, stage, park))
    if not due:
        return done
    try:
        findings: Mapping[str, Any] | None = retry.evidence(github.repo)
    except Exception:  # noqa: BLE001 - an unreadable store must not close a reopened PR
        findings = None
    retries = (findings or {}).get("retries", {})
    evidences: dict[int, disposition.Evidence] = {}
    for item, pull, names, _head_value, stage, _park in due:
        issue = retry.linked_issue(pull)
        issue_object = retry.issue_row(github, issue) if issue else None
        state_word = (
            str(issue_object.get("state") or "").lower() if issue_object is not None else "unknown"
        )
        changes = retry.real_diff(github, item.number) or (0, 0)
        evidences[item.number] = disposition.Evidence(
            pr=item.number,
            title=str(pull.get("title") or ""),
            stage=stage,
            loop_text=item.text(),
            reason=item.reason,
            runs=len(item.runs),
            wasted=item.wasted,
            issue_state=state_word or "unknown",
            real_files=changes[0],
            real_lines=changes[1],
            retries=int(retries.get(item.number, 0)),
            splittable=bool(issue_object and splittable(issue_object)),
            conflicted=(
                str(pull.get("mergeStateStatus") or "").upper() == "CONFLICTING"
                or "factory:merge-conflict" in names
            ),
        )
    choices = disposition.choose(evidences)
    stamp = int((now or datetime.now(UTC)).timestamp())
    for item, pull, names, head, stage, park in due:
        with factory_crash.item_failure(f"self-heal disposition #{item.number}"):
            decision = choices.get(item.number) or disposition.Disposition(
                disposition.PRESERVE, 0.0, "evidence"
            )
            if decision.choice == disposition.REPAIR:
                if budget.dry_run or not budget.take():
                    done.append(
                        {"pr": item.number, "status": "would-dispose", "action": decision.choice}
                    )
                    continue
                done.append(
                    retry.salvage(
                        github,
                        store,
                        pull,
                        stamp,
                        f"the loop disposition chose repair: {item.text()}",
                        release_park=False,
                    )
                )
                continue
            if decision.choice in (
                disposition.SUPERSEDED,
                disposition.REQUEUE,
                disposition.SPLIT,
            ):
                # A closure belongs to the head it judged: without that record a
                # person's reopen is invisible and the next sweep closes again.
                settled = retry.settled(findings or {}, item.number, head)
                if findings is None or settled:
                    done.append(
                        {
                            "pr": item.number,
                            "status": settled or "preserve",
                            "reason": settled or "closure evidence unreadable",
                            "head": head,
                        }
                    )
                    continue
                # A closure needs evidence judged at this exact head. A park
                # holds the head it judged; without one, a run that names no
                # head could belong to the head a push replaced. Absence of
                # evidence is not evidence, so never close on it.
                judged = bool(head) and bool(park) and head in parked_heads(park)
                attributable = (
                    bool(head) and bool(item.runs) and all(run.head == head for run in item.runs)
                )
                if not judged and not attributable:
                    done.append(
                        {
                            "pr": item.number,
                            "status": "preserve",
                            "reason": "no park or exact-head run at the current head",
                            "head": head,
                        }
                    )
                    continue
                if budget.dry_run or not budget.take():
                    done.append(
                        {
                            "pr": item.number,
                            "status": "would-dispose",
                            "action": decision.choice,
                        }
                    )
                    continue
                prefix = (
                    "superseded: "
                    if decision.choice == disposition.SUPERSEDED
                    else "a failed attempt: "
                )
                done.append(
                    retry.close(
                        github,
                        store,
                        pull,
                        {"texts": {item.number: item.text()}},
                        stamp,
                        prefix + item.text(),
                        force_split=decision.choice == disposition.SPLIT,
                        # The park is the boundary a reopen is measured from.
                        # Without one, every counted run names this head, so
                        # the oldest of them is the earliest moment the head
                        # could have been judged.
                        since=park["at"]
                        if judged
                        else min(run.at for run in item.runs),
                    )
                )
                continue
            text = park_text(item, str(pull.get("title") or ""))
            if budget.dry_run or not budget.take():
                done.append({"pr": item.number, "status": "would-park", "text": text})
                continue
            ref = park_ref(stage, head, park)
            entry = heal.event(
                kind=rules.LOOP_PARKED,
                pr=item.number,
                head=head,
                ref=ref,
                text=text,
                stage=stage,
                loop=item.to_dict(),
            )
            if not store.record([entry]):
                continue
            body = rules.comment_body(
                kind=rules.LOOP_PARKED, pr=item.number, head=head, ref=ref, text=text
            )
            github.api(f"issues/{item.number}/comments", "--method", "POST", payload={"body": body})
            done.append({"kind": rules.LOOP_PARKED, "pr": item.number, "head": head, "text": text})
    return done


def sync_parked(
    github: heal.GitHub,
    store: heal.Store,
    pulls: Sequence[Mapping[str, Any]],
    budget: Any,
) -> list[dict[str, Any]]:
    """Add ``factory:parked`` while the hold is in effect and remove it once it ends.

    Runs after ``park_loops``, so this pass reads the parks it just recorded.
    """
    if not store.enabled():
        return []
    parks = store.loop_evidence(loop.limits()[1])[1]

    def heads(row: Mapping[str, Any]) -> set[str]:
        park = parks.get(f"pr:{_number(row)}")
        return parked_heads(park) if park else set()

    rows = [row for row in pulls if state.PARKED in heal.labels(row) or _head(row) in heads(row)]
    if not rows:
        return []
    exempt = incident_pulls(github, pulls)
    done: list[dict[str, Any]] = []
    for row in rows:
        with factory_crash.item_failure(f"self-heal parked label #{_number(row)}"):
            number, names = _number(row), heal.labels(row)
            wanted = state.parked_in_effect(
                heads(row), _head(row), names, incident=number in exempt
            )
            action = state.change(names, state.PARKED, wanted)
            if action is None:
                continue
            if budget.dry_run or not budget.take():
                done.append({"pr": number, "label": state.PARKED, "status": f"would-{action}"})
                continue
            state.write(github, number, state.PARKED, action)
            done.append({"pr": number, "label": state.PARKED, "action": action})
    return done
