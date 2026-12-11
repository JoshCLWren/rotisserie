"""Bounded, additive child-label reconciliation inside the trusted split sweep.

The existing completion query supplies the cheap prefilter; only candidates
with missing metadata reach the authoritative child read under a target
operation lease. Issue bodies are never patched.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import factory_self_heal as heal
import factory_split_plan as plans
import factory_turso_leases as leases
from factory_state_labels import ensure
from factory_work_policy_base import BLOCKED_LABELS, eligibility, item_is_unowned
from factory_work_policy_priority import SPLIT_USER_BUG, priority_rank, split_labels


LABELS = "labels(first: 100) { nodes { name } totalCount }"


def snapshot_names(row: Any) -> set[str] | None:
    labels = row.get("labels") if isinstance(row, Mapping) else None
    if not isinstance(labels, Mapping) or not isinstance(labels.get("nodes"), list):
        return None
    if len(labels["nodes"]) != labels.get("totalCount"):
        return None
    return heal.labels({"labels": labels["nodes"]})


def missing(inherited: set[str], names: set[str]) -> list[str]:
    if ("factory" not in names or names & BLOCKED_LABELS or not item_is_unowned(names) or
            any(n.startswith("factory:") and n not in {"factory:unowned", SPLIT_USER_BUG} for n in names)):
        return []
    wanted = inherited - names
    if priority_rank(names):
        wanted = {n for n in wanted if not priority_rank([n])}
    existing_class = set(split_labels(names)) - {"factory", "factory:unowned"} - {
        n for n in names if priority_rank([n])
    }
    if existing_class:
        # A different explicit classification wins. An existing `bug` alone
        # is not an override of the parent's user-reported origin.
        wanted = {n for n in wanted if priority_rank([n]) or (n == SPLIT_USER_BUG and "bug" in names)}
    return sorted(wanted)


def reconcile_open(github: heal.GitHub, store: heal.Store, parent: int, children: Mapping[int, int],
                   snapshot: Mapping[str, Any], budget: Any) -> None:
    parent_names = snapshot_names(snapshot.get("parent"))
    if parent_names is None or budget.dry_run:
        return
    inherited = set(split_labels(parent_names)) - {"factory", "factory:unowned"}
    if not inherited:
        return
    for index, number in children.items():
        row = snapshot.get(f"c{number}")
        names = snapshot_names(row)
        author = (row or {}).get("author") or {}
        if (number == parent or names is None or row.get("state") != "OPEN"
                or author.get("__typename") != "Bot" or author.get("login") not in {"github-actions", "github-actions[bot]"}
                or not missing(inherited, names) or store.holder(number)):
            continue
        # Budget child changes; ensure() can separately define one repo label per process.
        if not budget.take():
            return
        token = leases.acquire_operation_lease(github.repo, "split-metadata", number)
        if not token:
            continue
        try:
            current = github.api(f"issues/{number}")
            body = str(current.get("body") or "")
            if (current.get("number") != number or current.get("state") != "open" or "pull_request" in current
                    or "labels" not in current or current.get("assignees")
                    or (current.get("user") or {}).get("login") != "github-actions[bot]"
                    or body.partition("\n")[0] != plans.child_marker(parent, index) or eligibility.is_manual_only(body)):
                continue
            wanted = missing(inherited, heal.labels(current))
            if wanted:
                if SPLIT_USER_BUG in wanted:
                    ensure(github, SPLIT_USER_BUG)
                github.api(f"issues/{number}/labels", "--method", "POST", payload={"labels": wanted})
        finally:
            leases.release_operation_lease(github.repo, number, token, "split-metadata-finished")
