"""Trusted split reconciliation never substitutes child closure for parent acceptance."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import factory_self_heal as heal
from factory_adopter import MARKER_PREFIX


def complete_parent(
    github: heal.GitHub, store: heal.Store, parent: int, entry: Mapping[str, Any], budget: Any
) -> dict[str, Any] | None:
    """Note a finished split; None while any child is open.

    Child delivery is advisory; only an independently closed parent is recorded closed.
    """
    from factory_self_heal_split import event

    import factory_split_obligations as obligations
    import factory_split_reconcile as repair
    import factory_turso_leases as leases

    children = sorted(entry["children"].values())
    plan = entry.get("plan") or {}
    if (not children or len(children) != len(set(children))
            or plan.get("parent") != parent
            or set(entry["children"]) != set(range(1, len(plan.get("children") or []) + 1))):
        return {"issue": parent, "status": "invalid stored split child identities"}
    fields = f"parent: issue(number: {parent}) {{ state stateReason {repair.LABELS} }} " + " ".join(
        f"c{n}: issue(number: {n}) {{ state stateReason author {{ login __typename }} {repair.LABELS} }}"
        for n in children
    )
    owner, name = github.repo.split("/", 1)
    data = github.graphql(
        f'query {{ repository(owner: "{owner}", name: "{name}") {{ {fields} }} }}'
    )
    snapshot = (data.get("data") or {}).get("repository") or {}
    if data.get("errors") or not snapshot.get("parent"):
        return {"issue": parent, "status": "parent state unavailable"}
    parent_row = snapshot["parent"]
    if parent_row.get("state") == "CLOSED":
        # Record what the independent acceptance/owner actually did, never close it here.
        reason = parent_row.get("stateReason")
        if not reason:
            return {"issue": parent, "status": "missing parent closure reason"}
        if not budget.dry_run and budget.take():
            store.record([event("closed", parent, str(reason), reason=reason)])
        return {"issue": parent, "status": "parent closed", "reason": reason}
    if parent_row.get("state") != "OPEN":
        return {"issue": parent, "status": "parent state unavailable"}
    found = [snapshot.get(f"c{n}") or {} for n in children]
    if any(row.get("state") == "OPEN" for row in found):
        repair.reconcile_open(github, store, parent, entry["children"], snapshot, budget)
        if not any(row.get("stateReason") in {"DUPLICATE", "NOT_PLANNED"} for row in found):
            return None
    try:
        edges = obligations.graph(github.repo, parent, children)
    except ValueError as exc:
        return {"issue": parent, "status": "split held", "reason": str(exc)}
    # Reuse the existing snapshot for ordinary completions; only transfers/undo need detail.
    facts = dict(zip(children, found, strict=True))
    if any(row.get("stateReason") != "COMPLETED" for row in found):
        facts = dict(obligations.read_facts(github.graphql, github.repo, set(edges)))
    outcome = obligations.resolve(owner, children, edges, facts)
    if outcome.state == "waiting":
        return {"issue": parent, "status": "split held", "reason": outcome.reason}
    if outcome.state == "cancelled" and entry.get("cancelled"):
        return None
    if outcome.state == "ready" and entry.get("announced"):
        return None
    if budget.dry_run or not budget.take() or store.holder(parent):
        return {"issue": parent, "status": f"would record {outcome.state}"}
    token = leases.acquire_operation_lease(github.repo, "split-completion", parent)
    if not token:
        return {"issue": parent, "status": "parent is leased"}
    try:
        if outcome.state == "cancelled":
            store.record([event("complete", parent, "cancelled", reason=outcome.reason)])
            return {"issue": parent, "status": "split undone: " + outcome.reason}
        marker = f"<!-- {MARKER_PREFIX}-factory-split-complete-v1:issue-{parent} -->"
        from factory_review_policy import controller_comment_bodies

        if not any(marker in body for body in controller_comment_bodies(github.comments(parent))):
            github.api(
                f"issues/{parent}/comments", "--method", "POST",
                payload={"body": f"{marker}\n\n**Factory split:** {outcome.reason}. "
                                 "After that acceptance a person may close it."},
            )
        store.record([event("complete", parent, "completed", reason=outcome.reason)])
        if all(row.get("stateReason") == "COMPLETED" for row in found):
            return {"issue": parent, "status": "complete: every child completed; left open"}
        return {"issue": parent, "status": outcome.reason}
    finally:
        leases.release_operation_lease(github.repo, parent, token, "split-completion-finished")
