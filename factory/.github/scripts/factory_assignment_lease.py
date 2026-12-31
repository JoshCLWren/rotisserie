"""Trusted assignment lease verdicts and result-time ownership revalidation.

The model-running factory job never receives the factory store token. A trusted
controller therefore computes the lease verdict for the exact assignment during
validation, and a trusted post-session job re-reads the store before accepting
the worker's result. An assignment-time verdict is advisory context only; it
never authorizes an expired or replaced claim.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Callable, Mapping
from typing import Any

import factory_state_ledger as ledger

CLEAR = "clear"
OWNER_RE = re.compile(r"^factory:(?:unowned|[0-9]+)$")
STAGE_LABELS = {
    "factory:building", "factory:review", "factory:changes-requested",
    "factory:ci", "factory:ready", "factory:blocked",
}


def _slug(value: object, limit: int = 80) -> str:
    text = re.sub(r"[^a-z0-9]+", "-", str(value or "").lower()).strip("-")
    return (text or "unknown")[:limit].strip("-") or "unknown"


def _held(holder: object) -> str:
    return f"held-by-{_slug(holder)}"


def _unavailable(reason: object) -> str:
    return f"unavailable-with-evidence-{_slug(reason)}"


def _holder(row: Mapping[str, Any]) -> str:
    operation = str(row.get("operation") or "")
    if operation:
        return operation if operation.startswith("external:") else f"operation-{operation}"
    worker = str(row.get("worker") or "")
    if worker:
        return f"worker-{worker}"
    return f"claim-{str(row.get('claim_id') or 'unknown')[:8]}"


def _check_target_rows(repo: str, worker: str, claim_id: str, targets: list[int]) -> str:
    if not targets:
        return _unavailable("missing exact claim targets")
    for number in sorted(set(int(target) for target in targets)):
        row = ledger.target_lease(repo, number)
        if row is None:
            return _unavailable(f"target lease #{number} is not active")
        if (
            row.get("operation")
            or str(row.get("worker") or "") != worker
            or str(row.get("claim_id") or "") != claim_id
        ):
            return _held(_holder(row))
    return CLEAR


def assignment_lease_verdict(
    repo: str, worker: str, number: int, claim_id: str, targets: list[int],
) -> str:
    """Return one trusted verdict for the exact assignment claim.

    ``clear`` is returned only when the store confirms every target row in the
    exact worker claim is held by this worker and claim id with no foreign or
    operation lease. A required but unreadable store is never ``clear``.
    """
    if not claim_id or type(number) is not int or number <= 0 or number not in targets:
        return _unavailable("assignment lacks an exact target claim")
    if not ledger.enabled():
        if ledger.required() or os.environ.get("GITHUB_ACTIONS") == "true":
            return _unavailable("factory store not connected")
        # Local/legacy no-store mode: the caller's active GitHub ownership
        # check is the only authority, and no store state is claimed.
        return CLEAR
    try:
        return _check_target_rows(repo, worker, claim_id, targets)
    except Exception as exc:  # noqa: BLE001 - unreadable store must fail closed
        return _unavailable(f"lease read failed {type(exc).__name__}")


def verify_result_ownership(
    repo: str, worker: str, claim_id: str, targets: list[int],
) -> dict[str, Any]:
    """Fresh store revalidation before accepting a completed worker's result."""
    if not claim_id or not targets:
        return {"verified": False, "verdict": _unavailable("missing exact claim")}
    if not ledger.enabled():
        return {"verified": False, "verdict": _unavailable("factory store not connected")}
    try:
        claim = ledger.worker_claim(repo, worker, active_only=True)
        if claim is None or claim[0] != claim_id:
            return {"verified": False, "verdict": _unavailable("claim is no longer active")}
        if sorted(set(int(n) for n in claim[1])) != sorted(set(int(n) for n in targets)):
            return {"verified": False, "verdict": _unavailable("claim targets changed")}
        verdict = _check_target_rows(repo, worker, claim_id, claim[1])
    except Exception as exc:  # noqa: BLE001 - unreadable store must fail closed
        return {"verified": False, "verdict": _unavailable(f"lease read failed {type(exc).__name__}")}
    return {"verified": verdict == CLEAR, "verdict": verdict}


def _default_api(args: list[str], payload: Mapping[str, Any] | None = None) -> Any:
    command = ["gh", "api", *args]
    stdin = None
    if payload is not None:
        command += ["--input", "-"]
        stdin = json.dumps(payload)
    completed = subprocess.run(
        command, input=stdin, capture_output=True, text=True, check=False, timeout=60,
    )
    if completed.returncode:
        raise RuntimeError((completed.stderr or completed.stdout or "gh api failed").strip())
    return json.loads(completed.stdout) if completed.stdout.strip() else {}


def demote_stale_review_result(
    repo: str,
    assignment: Mapping[str, Any],
    *,
    api: Callable[[list[str], Mapping[str, Any] | None], Any] | None = None,
) -> dict[str, Any]:
    """Withdraw factory:ready left by a stale review result, guarded by live state."""
    call = api or _default_api
    kind = str(assignment.get("kind") or "")
    number = assignment.get("number")
    worker = str(assignment.get("worker") or "")
    head = str(assignment.get("head") or "")
    if kind != "pr" or type(number) is not int or number <= 0 or not worker or not re.fullmatch(
        r"[0-9a-f]{40}", head
    ):
        return {"demoted": False, "reason": "not-a-pr-review"}
    try:
        pr = call([f"repos/{repo}/pulls/{number}"], None)
    except Exception as exc:  # noqa: BLE001 - read failure must not guess labels
        return {"demoted": False, "reason": f"pull-read-failed:{type(exc).__name__}"}
    if str(pr.get("state") or "") != "open":
        return {"demoted": False, "reason": "not-open"}
    if str((pr.get("head") or {}).get("sha") or "") != head:
        return {"demoted": False, "reason": "head-moved"}
    labels = {
        str(label.get("name") if isinstance(label, Mapping) else label)
        for label in (pr.get("labels") or [])
    }
    active_owners = {
        label for label in labels if OWNER_RE.fullmatch(label) and label != "factory:unowned"
    }
    if active_owners and active_owners != {f"factory:{worker}"}:
        return {"demoted": False, "reason": "foreign-owner"}
    if "factory:ready" not in labels:
        return {"demoted": False, "reason": "not-ready"}
    new_labels = {
        label for label in labels
        if not OWNER_RE.fullmatch(label)
        and label not in STAGE_LABELS
        and label not in {"factory", "factory:available", "factory:approved"}
    }
    new_labels.update({"factory", "factory:unowned", "factory:review"})
    try:
        call(
            [f"repos/{repo}/issues/{number}/labels", "--method", "PUT"],
            {"labels": sorted(new_labels)},
        )
    except Exception as exc:  # noqa: BLE001
        return {"demoted": False, "reason": f"label-write-failed:{type(exc).__name__}"}
    return {"demoted": True, "reason": "stale-review-result", "head": head}
