"""Exact assignment scope for factory work: stage resolution, attestation, inspection.

Split out of factory-work-controller.py, which may only shrink (file size ratchet).
"""
from __future__ import annotations

import sys
from collections.abc import Callable, Iterable
from typing import Any

import factory_state_ledger
from factory_work_policy import STAGE_PRECEDENCE, labels_of, owner_of, stage_of


class AssignmentSkipped(RuntimeError):
    """One candidate cannot be handed off; skip it, never crash the pass."""


def assignment_skip(reason: str, number: int) -> dict[str, object]:
    """A validated-but-unexecutable assignment: a skip, never a crash.

    Dispatch leases from a snapshot; the PR can start or finish CI, gain a
    conflict, or move stage before trusted validation reads it again. That race
    is expected, so the run reports ``kind: none`` and the workflow releases the
    lease without starting a model or recording a factory crash.
    """
    return {
        'kind': 'none',
        'reason': 'assignment_not_executable',
        'detail': f'{reason}; target #{number} was released before a model run',
        'number': number,
    }


def live_pr_stage(live: dict[str, Any]) -> str:
    """Stage of a live PR; an owned PR with no stage label is still being built.

    Conflicted or freshly opened factory PRs can carry no stage label. The
    assignment scope needs a non-empty stage, and dispatch/validation must
    agree on the same value.
    """
    return stage_of(labels_of(live)) or 'factory:building'


def attest_or_skip(repo: str, context: dict[str, object], release: Callable[[], object]) -> dict[str, object]:
    """Attest an exact PR assignment; on an invalid scope release the claim and skip."""
    try:
        assignment = factory_state_ledger.attest_assignment(repo, context)
        if assignment.get("stage") == "factory:ci" and assignment.get("claim_id"):
            import factory_main_health
            from factory_main_repair_diagnostics import evidence

            try:
                route = evidence(repo, str(assignment.get("head")), assignment.get("linked_issue"))
            except (factory_main_health.GitHubError, TypeError, ValueError, KeyError):
                route = {}  # No trustworthy match: keep the original repair assignment.
            if route:
                assignment = {**assignment, "main_repair_owner": route}
        return assignment
    except factory_state_ledger.InvalidAssignmentScope as exc:
        print(f"[factory-controller] skipping {context.get('kind')} #{context.get('number')} "
              f"for worker={context.get('worker')}: {exc}", file=sys.stderr)
        try:
            release()
        except Exception as release_exc:
            print('[factory-controller] release after invalid scope failed '
                  f'({type(release_exc).__name__})', file=sys.stderr)
        raise AssignmentSkipped(str(exc)) from None


def owned_assignment(
    worker: str, issues: Iterable[dict[str, Any]], prs: Iterable[dict[str, Any]],
) -> dict[str, Any]:
    """The item a fixed-model worker currently owns: its first PR, else its first issue."""
    owner = f'factory:{worker}'
    for kind, items, default_stage in (('pr', prs, 'factory:review'), ('issue', issues, 'factory:building')):
        item = next((entry for entry in items if owner_of(labels_of(entry)) == owner), None)
        if item is not None:
            labels = labels_of(item)
            stage = next((name for name in STAGE_PRECEDENCE if name in labels), default_stage)
            return {'kind': kind, 'number': int(item['number']), 'stage': stage, 'owner': owner}
    return {'kind': 'none'}
