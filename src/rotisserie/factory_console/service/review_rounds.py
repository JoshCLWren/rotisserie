"""Read-only watchdog for fixed-worker review rounds recorded by the controller."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from rotisserie.factory_console import runtime
from rotisserie.factory_console.github import Obj, string


@dataclass(frozen=True)
class Round:
    worker: str
    head: str
    started: int
    deadline: int
    state: str
    sla: str
    detail: str
    receipt: str


@dataclass(frozen=True)
class _Receipt:
    created: float
    current_at: float
    worker: str
    head: str
    state: str
    detail: str
    url: str


def _receipt_times(row: Obj) -> tuple[float, float] | None:
    """Current text is only evidenced at its last update, not original creation."""
    try:
        created = datetime.fromisoformat(string(row, "created_at"))
        updated = datetime.fromisoformat(string(row, "updated_at"))
        if created.tzinfo is None or updated.tzinfo is None:
            return None
        first, current = created.timestamp(), updated.timestamp()
    except ValueError, OverflowError, OSError:
        return None
    return (first, current) if first <= current else None


def rounds(
    records: Sequence[Obj], *, pr: int, head: str, owner: str, stage: str, now: int, ttl: int
) -> tuple[Round, ...]:
    policy = runtime.module("factory_review_policy")
    receipts = runtime.module("factory_review_lease")
    prefix = re.escape(policy.MARKER_PREFIX)
    claim = re.compile(
        rf"<!-- {prefix}-factory-controller-claim-v1:pr-{pr}:(\d+):(\d{{10}})"
        r":source=[a-z-]+:action=review:head=([0-9a-f]{40}) -->"
    )
    starts: dict[tuple[int, str, str], str] = {}
    outcomes: list[_Receipt] = []
    for row in records:
        if not policy.controller_comment_bodies([row]):
            continue
        body = string(row, "body")
        first = body.partition("\n")[0]
        url = string(row, "html_url")
        match = claim.fullmatch(first)
        if match:
            starts[(int(match[2]), match[1], match[3])] = url
            continue
        blocked = receipts.parse_blocked_receipt(body)
        verdict = blocked or policy.parse_review_marker(first)
        if not verdict or int(verdict["pr"]) != pr:
            continue
        times = _receipt_times(row)
        if times is None:
            continue
        state = "blocked" if blocked else "verdict-posted"
        detail = verdict["detail"] if blocked else verdict["verdict"]
        outcomes.append(_Receipt(*times, verdict["reviewer"], verdict["head"], state, detail, url))
    attempts = sorted(starts)
    results: list[Round] = []
    for i, (started, worker, reviewed_head) in enumerate(attempts):
        deadline = started + ttl
        end = attempts[i + 1][0] if i + 1 < len(attempts) else None
        proof = sorted(
            (
                item
                for item in outcomes
                if item.worker == worker
                and item.head == reviewed_head
                # Creation binds the receipt to its original round; an edit
                # cannot turn it into a timely receipt or move it to a later round.
                and started <= item.created <= item.current_at <= now
                and (end is None or item.current_at < end)
            ),
            key=lambda item: item.current_at,
        )
        if proof:
            latest = proof[-1]
            state, detail, url = latest.state, latest.detail, latest.url
            sla = "met" if proof[0].current_at <= deadline else "missed"
        else:
            url = starts[(started, worker, reviewed_head)]
            if reviewed_head != head:
                # A moved head does not revoke a recorded review, but it does
                # not prove when an unreceipted assignment ended either.
                results.append(
                    Round(
                        worker,
                        reviewed_head,
                        started,
                        deadline,
                        "unknown",
                        "missed" if now >= deadline or end is not None else "unknown",
                        "Earlier head; no matching round receipt is recorded.",
                        url,
                    )
                )
                continue
            sla = "missed" if now >= deadline or end is not None else "pending"
            assigned = owner == f"factory:{worker}" and stage == "factory:review"
            if end is None and now < deadline and assigned:
                state, detail = "working", "Assigned; waiting for a verdict or an exact blocker."
            else:
                state = "blocked"
                detail = "No round receipt. Check the review run and verdict-posting fallback."
        results.append(Round(worker, reviewed_head, started, deadline, state, sla, detail, url))
    return tuple(results)
