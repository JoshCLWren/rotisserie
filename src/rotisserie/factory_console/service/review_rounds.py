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
    started: int
    deadline: int
    state: str
    sla: str
    detail: str
    receipt: str


def rounds(
    records: Sequence[Obj], *, pr: int, head: str, owner: str, stage: str, now: int, ttl: int
) -> tuple[Round, ...]:
    policy = runtime.module("factory_review_policy")
    receipts = runtime.module("factory_review_lease")
    prefix = re.escape(policy.MARKER_PREFIX)
    claim = re.compile(
        rf"<!-- {prefix}-factory-controller-claim-v1:pr-{pr}:(\d+):(\d{{10}})"
        rf":source=[a-z-]+:action=review:head={re.escape(head)} -->"
    )
    starts: dict[tuple[int, str], str] = {}
    outcomes: list[tuple[float, str, str, str, str]] = []
    for row in records:
        if not policy.controller_comment_bodies([row]):
            continue
        body = string(row, "body")
        first = body.partition("\n")[0]
        url = string(row, "html_url")
        match = claim.fullmatch(first)
        if match:
            starts[(int(match[2]), match[1])] = url
            continue
        blocked = receipts.parse_blocked_receipt(body)
        verdict = blocked or policy.parse_review_marker(first)
        if not verdict or verdict["head"] != head or int(verdict["pr"]) != pr:
            continue
        try:
            created = datetime.fromisoformat(string(row, "created_at"))
            if created.tzinfo is None:
                continue
            at = created.timestamp()
        except ValueError:
            continue
        state = "blocked" if blocked else "verdict-posted"
        detail = verdict["detail"] if blocked else verdict["verdict"]
        outcomes.append((at, verdict["reviewer"], state, detail, url))
    attempts = sorted(starts)
    results: list[Round] = []
    for i, (started, worker) in enumerate(attempts):
        deadline = started + ttl
        end = attempts[i + 1][0] if i + 1 < len(attempts) else None
        proof = sorted(
            (
                item
                for item in outcomes
                if item[1] == worker
                and started <= item[0] <= now
                and (end is None or item[0] < end)
            ),
            key=lambda item: item[0],
        )
        if proof:
            _, _, state, detail, url = proof[-1]
            sla = "met" if proof[0][0] <= deadline else "missed"
        else:
            url = starts[(started, worker)]
            sla = "missed" if now >= deadline or end is not None else "pending"
            assigned = owner == f"factory:{worker}" and stage == "factory:review"
            if end is None and now < deadline and assigned:
                state, detail = "working", "Assigned; waiting for a verdict or an exact blocker."
            else:
                state = "blocked"
                detail = "No round receipt. Check the review run and verdict-posting fallback."
        results.append(Round(worker, started, deadline, state, sla, detail, url))
    return tuple(results)
