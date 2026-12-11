#!/usr/bin/env python3
"""Oversized issues split themselves: dispatch, create the children, track the parent.

An issue the intake guard labeled ``factory:needs-split`` (over the body limit,
or labeled umbrella or tracking), or a ``factory`` issue labeled ``umbrella``
even after a merged slice made it ``factory:ready``, gets one ``split`` run on the model with
the best track record for splits, through the dispatcher's targeted path
(``target=split:N``). The trusted Entry persister records the validated plan in
the store once per parent (``factory_split_plan``). A run whose plan failed
validation (or that wrote none) is retried at once, and its reason is a comment
the next run reads; a run that crashed or hit a provider failure is retried
after ``RETRY_SECONDS``. Only a dispatch that started a split run counts
toward ``MAX_DISPATCHES``; one the dispatcher deferred is sent again after
``START_SECONDS``. This sweep step then:

* creates the children in blocker order, each with ``factory``,
  ``factory:unowned``, a ``Part of #PARENT.`` line and a ``Blocked by:`` list of
  its siblings. GitHub has no transactions, so every created child is a store
  event, and a later pass resumes the same plan: it adopts a child it created
  but did not record (by the body marker) before it creates a new one;
* writes ``parent-child`` and sibling ``blocks`` links to ``factory_deps``,
  labels the parent ``tracking`` and posts the checklist with the split-done
  marker. The store plan keeps the parent from being split again, and a child
  is never split (depth 1);
* closes the parent once every child closed as completed. A child closed as not
  planned is the owner's undo: the parent stays open.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import factory_self_heal as heal
import factory_split_plan as plans
from factory_adopter import MARKER_PREFIX

DISPATCH_WORKFLOW = "fixed-model-factory-dispatch.yml"
RETRY_SECONDS = 6 * 3600
START_SECONDS = 20 * 60
MAX_SENDS = 12
MAX_DISPATCHES = plans.MAX_DISPATCHES
TRACKING = "tracking"
EVENT = "factory_split"
LISTINGS = ("factory%3Aneeds-split", "factory%2Cumbrella")


def statement(repo: str) -> tuple[str, dict[str, Any]]:
    return (
        "SELECT created_at, detail ->> 'kind' AS kind, detail ->> 'issue' AS issue,"
        " detail ->> 'index' AS idx, detail ->> 'child' AS child, detail ->> 'plan' AS plan,"
        " detail ->> 'source' AS source"
        " FROM factory_state_events WHERE repo = :repo AND event_type = :event",
        {"repo": repo, "event": EVENT},
    )


def state(repo: str) -> dict[int, dict[str, Any]]:
    """Per parent: its plan, created children, dispatch times and how far it got."""
    import json

    import factory_turso_core as core

    rows = core.store().reads([statement(repo)])[0]
    found: dict[int, dict[str, Any]] = {}
    for row in sorted(rows, key=lambda row: int(row["created_at"])):
        if not str(row["issue"] or "").isdecimal():
            continue
        entry = found.setdefault(
            int(row["issue"]),
            {
                "plan": None,
                "at": None,
                "children": {},
                "dispatches": [],
                "sources": [],
                "rejected": [],
                "done": False,
                "closed": False,
            },
        )
        at = datetime.fromtimestamp(int(row["created_at"]), UTC)
        kind = row["kind"]
        if kind == "plan":
            plan = row["plan"]
            try:
                entry["plan"] = json.loads(plan) if isinstance(plan, str) else plan
            except ValueError:
                entry["plan"] = None
            entry["at"] = at
        elif kind == "child":
            entry["children"][int(row["idx"])] = int(row["child"])
        elif kind == "dispatch":
            entry["dispatches"].append(at)
            entry["sources"].append(str(row.get("source") or ""))
        elif kind == "rejected":
            entry["rejected"].append(at)
        elif kind in ("done", "closed"):
            entry[kind] = True
    return found


def event(kind: str, issue: int, ref: str, **detail: object) -> dict[str, Any]:
    return {
        "event_type": EVENT,
        "event_id": f"split:{kind}:{issue}:{ref}",
        "worker": "0",
        "kind": kind,
        "issue": issue,
        **detail,
    }


def dispatch_inputs(
    parent: int, skip: Collection[str] = ()
) -> tuple[dict[str, str], str, str] | None:
    import factory_model_track_record as track
    from factory_self_heal_park_retry import runtime_model

    found = (track.best("split", skip) if skip else None) or track.best("split")
    if found is None:
        return None
    source, model, why = found
    name = runtime_model(source, model)
    if not name:
        return None
    inputs = {
        "mode": "smoke",
        "action": "advance",
        "provider": source,
        "model": name,
        "force_slot": "true",
        "target": f"split:{parent}",
    }
    return inputs, f"{name} ({why})", source


def splittable(issue: Mapping[str, Any]) -> bool:
    """Held for its size or label, and no one else's: a merged slice (``factory:ready``) is fine.

    A child, an epic or PRD, an acceptance parent and an issue that already
    lists its children (``- [ ] #N``) are never split.
    """
    from factory_issue_intake_guard import split_reason
    from factory_work_policy_base import eligibility, item_is_unowned

    import factory_state_labels as labels

    names = heal.labels(issue)
    body = str(issue.get("body") or "")
    if "pull_request" in issue or "factory" not in names or labels.BYPASS & names:
        return False
    if plans.is_child(body) or names & {"epic", "prd"} or split_reason(issue) is None:
        return False
    if eligibility.is_manual_only(body) or eligibility.is_acceptance_parent(body):
        return False
    if eligibility.ACCEPTANCE_PARENT_CHILD_RE.search(body):
        return False
    return item_is_unowned(names)


def due(
    github: heal.GitHub, number: int, tries: Sequence[datetime], rejected: int, now: datetime
) -> tuple[bool, int]:
    """Whether the issue gets another split run now.

    Only a dispatch that started a split run (a controller split claim) counts
    toward ``MAX_DISPATCHES``. A dispatch the dispatcher deferred, for example
    to a cooling provider, is sent again after ``START_SECONDS``, to another
    provider when one has a proven split record. A run whose plan was rejected
    is retried at once; any other run waits ``RETRY_SECONDS``. Also returns how
    many dispatches started a run.
    """
    if len(tries) >= MAX_SENDS:
        return False, 0
    runs = plans.history(github.comments(number), number)["runs"]
    if len(runs) >= MAX_DISPATCHES:
        return False, len(runs)
    since = now - tries[-1]
    if len(tries) > len(runs):
        return since >= timedelta(seconds=START_SECONDS), len(runs)
    rejected_run = bool(runs) and runs[-1].get("end") == "rejected"
    retry = rejected_run or rejected >= len(runs) or since >= timedelta(seconds=RETRY_SECONDS)
    return retry, len(runs)


def dispatch_splits(
    github: heal.GitHub,
    store: heal.Store,
    found: Mapping[int, Mapping[str, Any]],
    budget: Any,
    now: datetime,
) -> list[dict[str, Any]]:
    """One split run per pass, for the oldest held issue with no plan."""
    listed: dict[int, Mapping[str, Any]] = {}
    for query in LISTINGS:
        rows = github.api(f"issues?labels={query}&state=open&per_page=50")
        listed |= {int(row["number"]): row for row in (rows if isinstance(rows, list) else [])}
    for number, issue in sorted(listed.items()):
        entry = found.get(number, {})
        if entry.get("at") is not None or not splittable(issue):
            continue
        tries = entry.get("dispatches", [])
        started = 0
        if tries:
            ready, started = due(github, number, tries, len(entry.get("rejected", [])), now)
            if not ready:
                continue
        skip = {source for source in entry.get("sources", [])[started:] if source}
        chosen = dispatch_inputs(number, skip)
        if chosen is None:
            return [{"issue": number, "status": "no proven model for split"}]
        if budget.dry_run or not budget.take():
            return [{"issue": number, "status": "would-dispatch"}]
        inputs, model, source = chosen
        entry_id = str(len(tries) + 1)
        if not store.record([event("dispatch", number, entry_id, model=model, source=source)]):
            return []
        github.api(
            f"actions/workflows/{DISPATCH_WORKFLOW}/dispatches",
            "--method",
            "POST",
            payload={"ref": "main", "inputs": inputs},
        )
        return [{"issue": number, "status": "split run dispatched", "model": model}]
    return []


def _adoptable(github: heal.GitHub, since: datetime) -> dict[str, int]:
    """Issues the factory created since the plan, by child marker."""
    stamp = since.strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = github.api(
        f"issues?creator=github-actions%5Bbot%5D&state=all&since={stamp}&per_page=100"
    )
    found: dict[str, int] = {}
    for row in rows if isinstance(rows, list) else []:
        first = str(row.get("body") or "").split("\n", 1)[0]
        if plans.is_child(first):
            found[first] = int(row["number"])
    return found


def _open_children(github: heal.GitHub, parent: int) -> tuple[dict[str, int], dict[str, int]]:
    """Open issues that already are children of ``parent``: by marker and by exact title.

    A split run can be repeated: a second plan for a parent whose children
    already exist (made by an earlier plan the store never recorded, or by
    another operator path with no marker) must reuse them, not file copies.
    Returns ``(marker -> number, title -> number)``, oldest issue first.
    """
    marked: dict[str, int] = {}
    titled: dict[str, int] = {}
    for page in range(1, 11):
        rows = github.api(f"issues?state=open&labels=factory&sort=created&direction=asc&per_page=100&page={page}")
        rows = rows if isinstance(rows, list) else []
        for row in rows:
            number = int(row["number"])
            if "pull_request" in row or number == parent:
                continue
            first = str(row.get("body") or "").split("\n", 1)[0]
            if plans.is_child(first):
                marked.setdefault(first, number)
            else:
                titled.setdefault(" ".join(str(row.get("title") or "").split()), number)
        if len(rows) < 100:
            break
    return marked, titled


def create_children(
    github: heal.GitHub, store: heal.Store, parent: int, entry: Mapping[str, Any], budget: Any
) -> dict[str, Any]:
    # Revalidate the entire stored plan before any GitHub or ledger writes.
    # Checking one child at a time leaves partial plans on a deterministic
    # validation error; transport failures still use the normal resume path.
    try:
        if not isinstance(entry["plan"], dict) or entry["plan"].get("parent") != parent:
            raise plans.PlanError("stored plan parent does not match")
        plan = plans.validate(entry["plan"], parent)
        numbers: dict[int, int] = dict(entry["children"])
        if (
            not numbers.keys() <= set(plan["order"])
            or any(type(n) is not int or n <= 0 or n == parent for n in numbers.values())
            or len(set(numbers.values())) != len(numbers)
        ):
            raise plans.PlanError("invalid recorded child identities")
        # Validate known sibling numbers too; reserve distinct placeholders
        # for children not yet created without mutating the recorded mapping.
        proposed = dict(numbers)
        placeholder = max([plans.PLACEHOLDER, parent, *numbers.values()]) + 1
        for index in plan["order"]:
            if index not in proposed:
                proposed[index] = placeholder
                placeholder += 1
        for index, child in enumerate(plan["children"], start=1):
            body = plans.compose(parent, index, child, proposed)
            plans.check_body(body, {proposed[b] for b in child["blocked_by"]}, plans.body_limit())
    except plans.PlanError as exc:
        return {"issue": parent, "status": "invalid stored split plan", "reason": str(exc)}
    from factory_state_labels import ensure
    from factory_work_policy_priority import SPLIT_USER_BUG, split_labels

    # Source inheritance only from the current authoritative parent, never model output.
    parent_row = github.api(f"issues/{parent}")
    if not isinstance(parent_row, Mapping) or parent_row.get("number") != parent or "labels" not in parent_row:
        return {"issue": parent, "status": "parent metadata unavailable"}
    child_labels = split_labels(heal.labels(parent_row))
    from factory_work_policy_candidates import issue_is_static_candidate

    for index, child in enumerate(plan["children"], start=1):
        candidate = {"number": proposed[index], "state": "open", "body": plans.compose(parent, index, child, proposed),
                     "labels": [{"name": name} for name in child_labels]}
        if not issue_is_static_candidate(candidate, set()):
            return {"issue": parent, "status": "invalid stored split plan", "reason": f"child {index} is ineligible"}
    children = plan["children"]
    adoptable: dict[str, int] | None = None
    open_marked: dict[str, int] = {}
    open_titled: dict[str, int] = {}
    for index in plan["order"]:
        if index in numbers:
            continue
        child = children[index - 1]
        body = plans.compose(parent, index, child, numbers)
        plans.check_body(body, {numbers[b] for b in child["blocked_by"]}, plans.body_limit())
        if adoptable is None:
            adoptable = _adoptable(github, entry["at"] - timedelta(minutes=5))
            open_marked, open_titled = _open_children(github, parent)
        number = adoptable.get(plans.child_marker(parent, index))
        number = number or open_marked.get(plans.child_marker(parent, index))
        number = number or open_titled.pop(" ".join(child["title"].split()), None)
        if number is None:
            if budget.dry_run or not budget.take():
                return {"issue": parent, "status": "would-create", "created": len(numbers)}
            if SPLIT_USER_BUG in child_labels:
                ensure(github, SPLIT_USER_BUG)
            row = github.api(
                "issues",
                "--method",
                "POST",
                payload={
                    "title": child["title"],
                    "body": body,
                    "labels": child_labels,
                },
            )
            number = int(row["number"])
        store.record([event("child", parent, str(index), index=index, child=number)])
        numbers[index] = number
    return finish_parent(github, store, parent, plan, numbers)


def write_links(repo: str, parent: int, plan: Mapping[str, Any], numbers: Mapping[int, int]) -> None:
    """Parent-child and sibling ``blocks`` links in the dependency store; safe to repeat."""
    import factory_deps as deps

    for index, child in enumerate(plan["children"], start=1):
        deps.add(repo, parent, numbers[index], "parent-child")
        for blocker in child["blocked_by"]:
            deps.add(repo, numbers[blocker], numbers[index], "blocks")


def done_marker(parent: int) -> str:
    return f"<!-- {MARKER_PREFIX}-{plans.DONE_MARKER}:issue-{parent} -->"


def finish_parent(
    github: heal.GitHub,
    store: heal.Store,
    parent: int,
    plan: Mapping[str, Any],
    numbers: Mapping[int, int],
) -> dict[str, Any]:
    write_links(github.repo, parent, plan, numbers)
    marker = done_marker(parent)
    if not any(marker in str(c.get("body") or "") for c in github.comments(parent)):
        items = "\n".join(
            f"- [ ] #{numbers[i]} {child['title']}"
            for i, child in enumerate(plan["children"], start=1)
        )
        body = (
            f"{marker}\n\n**Factory split:** issue #{parent} is now tracked through"
            f" {len(numbers)} child issues, created from a split run. The factory works"
            " the children and closes this issue when every child is completed. To undo"
            f" the split, close the children.\n\n{items}\n"
        )
        github.api(f"issues/{parent}/comments", "--method", "POST", payload={"body": body})
    github.api(f"issues/{parent}/labels", "--method", "POST", payload={"labels": [TRACKING]})
    store.record([event("done", parent, "1", children=sorted(numbers.values()))])
    return {"issue": parent, "status": "split done", "children": sorted(numbers.values())}


def close_parent(
    github: heal.GitHub, store: heal.Store, parent: int, entry: Mapping[str, Any], budget: Any
) -> dict[str, Any] | None:
    """Close the parent when every child closed as completed; None while any is open."""
    children = sorted(entry["children"].values())
    import factory_split_reconcile as repair

    fields = f"parent: issue(number: {parent}) {{ {repair.LABELS} }} " + " ".join(
        f"c{n}: issue(number: {n}) {{ state stateReason author {{ login __typename }} {repair.LABELS} }}" for n in children
    )
    owner, name = github.repo.split("/", 1)
    data = github.graphql(
        f'query {{ repository(owner: "{owner}", name: "{name}") {{ {fields} }} }}'
    )
    snapshot = (data.get("data") or {}).get("repository") or {}
    found = [snapshot.get(f"c{n}") for n in children]
    if any(not row or row.get("state") != "CLOSED" for row in found):
        repair.reconcile_open(github, store, parent, entry["children"], snapshot, budget)
        return None
    if any(row.get("stateReason") != "COMPLETED" for row in found):
        store.record([event("closed", parent, "undone")])
        return {"issue": parent, "status": "split undone: a child closed as not planned"}
    github.api(
        f"issues/{parent}/comments",
        "--method",
        "POST",
        payload={
            "body": f"**Factory split:** every child of #{parent} is completed, so it is closed."
        },
    )
    github.api(
        f"issues/{parent}",
        "--method",
        "PATCH",
        payload={"state": "closed", "state_reason": "completed"},
    )
    store.record([event("closed", parent, "completed")])
    return {"issue": parent, "status": "closed: every child completed"}


def report_invalid_plan(github: heal.GitHub, parent: int, reason: str, budget: Any) -> None:
    """Surface a quarantined immutable plan once; do not discard existing child identities."""
    from factory_review_policy import controller_comment_bodies

    marker = f"<!-- {MARKER_PREFIX}-factory-split-invalid-v1:issue-{parent} -->"
    if budget.dry_run or any(marker in body for body in controller_comment_bodies(github.comments(parent))):
        return
    if not budget.take():
        return
    github.api(
        f"issues/{parent}/comments", "--method", "POST",
        payload={"body": f"{marker}\n\n**Factory split blocked:** {reason}. "
                 "The stored plan needs operator reconciliation before dispatch can resume. "
                 "Existing child identities have been preserved; no children or links were created."},
    )


def advance_splits(
    github: heal.GitHub,
    store: heal.Store,
    pulls: Sequence[Mapping[str, Any]],
    budget: Any,
    *,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Resume recorded plans, close finished parents, then dispatch one new split."""
    if not store.enabled():
        return []
    found = state(github.repo)
    done: list[dict[str, Any]] = []
    for parent, entry in sorted(found.items()):
        if entry["at"] is not None and not entry["done"]:
            row = create_children(github, store, parent, entry, budget)
            done.append(row)
            if row["status"] == "invalid stored split plan":
                report_invalid_plan(github, parent, row["reason"], budget)
        elif entry["done"] and not entry["closed"] and entry["children"]:
            row = close_parent(github, store, parent, entry, budget)
            if row:
                done.append(row)
    done += dispatch_splits(github, store, found, budget, now or datetime.now(UTC))
    return done
