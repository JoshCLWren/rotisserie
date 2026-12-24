"""Fenced, audited release statements for the existing dependency store (#364)."""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Any

import factory_turso_core as core
from factory_state_ledger_core import _target_key

if TYPE_CHECKING:
    from factory_deps import Link


def release_event(
    repo: str,
    found: Link,
    reason: str,
    *,
    event_id: str,
    guard: tuple[str, dict[str, Any]],
) -> tuple[str, dict[str, Any]]:
    """The audit event for one released link; ``event_id`` makes it idempotent."""
    return core.event_insert(
        repo,
        "github-actions",
        "dependency_released",
        {
            "event_id": event_id,
            "src": found.src,
            "dst": found.dst,
            "kind": found.kind,
            "origin": found.origin,
            "reason": reason,
        },
        subject_type="issue",
        subject_number=found.dst,
        guard=guard,
    )


def factory_release_statements(
    repo: str, found: Link, reason: str
) -> list[tuple[str, dict[str, Any]]]:
    """Make the audit and actual delete indivisible, including late ownership changes."""
    params = {"repo": repo, "src": found.src, "dst": found.dst, "kind": found.kind}
    free, free_params = core.free_keys_guard([_target_key(repo, found.dst)])
    slots, slot_params = core.free_slot_targets_guard([found.dst])
    row = "repo = :repo AND src = :src AND dst = :dst AND kind = :kind AND origin = 'factory'"
    guard = f"EXISTS (SELECT 1 FROM factory_dep WHERE {row}) AND {free} AND {slots}"
    if reason == "sibling-body-removed":
        # The shared parent was observed during planning; it must still exist.
        guard += (
            " AND EXISTS (SELECT 1 FROM factory_dep a JOIN factory_dep b"
            " ON a.repo = b.repo AND a.src = b.src"
            " WHERE a.repo = :repo AND a.kind = 'parent-child'"
            " AND b.kind = 'parent-child' AND a.dst = :src AND b.dst = :dst)"
        )
    # A genuinely re-added edge deserves its own receipt. This ID also
    # lets the delete depend on this exact guarded insertion in the same batch.
    event_id = f"dep-release:{repo}:{found.src}:{found.dst}:{found.kind}:{uuid.uuid4()}"
    event = release_event(
        repo,
        found,
        reason,
        event_id=event_id,
        guard=(guard, {**params, **free_params, **slot_params}),
    )
    allowed, receipt = core.event_guard(event_id)
    delete = (
        f"DELETE FROM factory_dep WHERE {row} AND {allowed} RETURNING src",
        {**params, **receipt},
    )
    return [event, delete]
