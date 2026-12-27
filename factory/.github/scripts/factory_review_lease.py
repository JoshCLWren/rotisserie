"""Authorize a semantic review verdict against the live target lease.

Split out of ``factory-review-controller.py``, which may only shrink
(its cap is derived from the base ref by ``scripts/check_file_size.py``).
The controller owns the GitHub reads; this
module owns only the lease decision so it can be tested in isolation.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from typing import Any

from factory_adopter import MARKER_PREFIX


def validate_review_lease(
    pr_number: int,
    worker: str,
    pr: dict[str, Any],
    *,
    labels_of: Callable[[dict[str, Any]], set[str]],
    is_owned: Callable[[int, str], bool],
) -> dict[str, Any] | None:
    """Reject review state changes not backed by the current worker lease.

    Returns ``{"status": "already-ready"}`` when the PR has already been
    promoted to ``factory:ready`` by another process — a normal race between
    the work controller assignment and the review session start. In that case
    the caller must skip the review instead of crashing.

    A review session may also rewrite its own stage label while it runs: the
    adopter label rules (and prompt-influenced models) can move a reviewed PR
    to ``factory:changes-requested`` before the verdict reaches the controller.
    The live owner label is the lease, so a verdict from the worker that still
    exclusively owns the target is authorized even after that stage move. A
    released or foreign-owned target is still rejected.
    """
    if str(pr.get("state")) != "OPEN":
        raise RuntimeError(f"PR #{pr_number} is not open")
    labels = labels_of(pr)
    if "factory:review" in labels:
        if f"factory:{worker}" not in labels or not is_owned(pr_number, worker):
            raise RuntimeError(f"PR #{pr_number} is not exclusively leased to Factory {worker}")
        return None
    if "factory:ready" in labels:
        return {"status": "already-ready"}
    if is_owned(pr_number, worker):
        # The lease owner moved the stage itself while reviewing. Its verdict
        # describes the exact head it was assigned; accept it and let the
        # verdict record the truthful next stage.
        return None
    raise RuntimeError(f"PR #{pr_number} is not in factory:review")


# This diagnostic receipt is deliberately outside the semantic verdict grammar.
# It cannot establish an approval, repair verdict or surviving merge authority.
_BLOCKED_RE = re.compile(
    rf"<!-- {re.escape(MARKER_PREFIX)}-factory-review-round-blocked-v1:"
    r"pr-(?P<pr>[1-9][0-9]*):head-(?P<head>[0-9a-f]{40}):"
    r"reviewer-(?P<reviewer>[1-9][0-9]*):status-(?P<status>[a-z0-9-]+) -->"
)
_HEADING = "### Factory semantic review · Factory "
_DETAILS = "<details><summary>Review output</summary>"


def blocked_note(
    *, pr: int, head: str, reviewer: str, verdict: str, status: str, note: str,
) -> str:
    """Add an exact-head diagnostic only for a fixed worker's NOT-READY round."""
    if verdict != "not-ready":
        return note
    marker = (
        f"<!-- {MARKER_PREFIX}-factory-review-round-blocked-v1:"
        f"pr-{pr}:head-{head}:reviewer-{reviewer}:status-{status} -->"
    )
    if not _BLOCKED_RE.fullmatch(marker):
        return note
    return f"{marker}\n\n{note}"


def review_comment_body(
    *, marker: str | None, reviewer: str, verdict: str, excerpt: str,
    note: str, acceptance_marker: str | None,
) -> str:
    """Render controller metadata before any model-provided excerpt."""
    parts = [value for value in (marker, acceptance_marker) if value]
    parts.append(f"{_HEADING}{reviewer} · {verdict.upper()}")
    if note:
        parts.append(note)
    if excerpt:
        parts.append(_DETAILS + "\n\n```text\n" + excerpt + "\n```\n</details>")
    return "\n\n".join(parts)


def parse_blocked_receipt(body: str) -> dict[str, str] | None:
    """Read only the controller receipt position, never a lookalike in its output."""
    parts = body.split("\n\n")
    # Earlier canonical markers (if any) retain their existing first-line position.
    while parts and re.fullmatch(r"<!-- [^\n]+ -->", parts[0]):
        parts.pop(0)
    if len(parts) < 2:
        return None
    receipt = _BLOCKED_RE.fullmatch(parts[1])
    if not receipt or parts[0] != f"{_HEADING}{receipt['reviewer']} · NOT-READY":
        return None
    reason = "\n\n".join(parts[2:]).split("\n\n" + _DETAILS, 1)[0].strip()
    if reason.startswith(_DETAILS):
        reason = ""
    return {**receipt.groupdict(), "detail": reason or receipt["status"]}


def target_holder_reason(number: int, holder: Mapping[str, Any]) -> str:
    """Describe the authoritative active target row, with no second store read."""
    operation = str(holder.get("operation") or "")
    if operation.startswith("external:"):
        actor, _, client = operation.removeprefix("external:").partition("/")
        name = f"outside agent {client} ({actor})"
    elif holder.get("worker"):
        name = f"factory worker {holder['worker']}"
    else:
        name = f"factory operation {operation or 'unknown'}"
    return f"{name} holds #{number} under claim {holder.get('claim_id')}"
