"""Bind a split plan handoff to trusted issue comments and the exact job log."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from factory_adopter import MARKER_PREFIX

_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_PRODUCERS = ("free-model", "omniroute", "nvidia")
_FAILED = "factory-split-store-failed-v1"


@dataclass(frozen=True)
class Accepted:
    claim_epoch: int
    handoff_epoch: int
    plan: object


def worker_matches(identity: str, worker: str) -> bool:
    return any(identity == f"opencode-{source}-factory-{worker}" for source in _PRODUCERS)


def release_end(release: Mapping[str, Any]) -> str:
    """How the released run ended; only an exact plan handoff accepts a plan."""
    ends = {"split-plan-handoff": "handoff", "split-plan-rejected": "rejected"}
    return ends.get(str(release["reason"]), "released")


def issue_releases(repo: str, issue: int) -> list[dict[str, Any]]:
    """Every recorded release of this issue, oldest first."""
    import factory_release_receipts

    return factory_release_receipts.read(repo, 0, number=issue)


def unique_release_index(claim_epochs: Sequence[int], release_epoch: int) -> int | None:
    """Only a unique still-open claim not newer than the release may end."""
    matches = [i for i, epoch in enumerate(claim_epochs) if epoch <= release_epoch]
    return matches[0] if len(matches) == 1 else None


def accepted(
    log: str,
    comments: Sequence[Mapping[str, Any]],
    releases: Sequence[Mapping[str, Any]],
    issue: int,
    worker: str,
) -> Accepted | None:
    """The completed job's wrapper plan and release must match a trusted split claim.

    A model-provided plan or release message alone is not custody. Pair the
    controller-authored claim and the release recorded in the store with the
    wrapper's dated plan and handoff lines from the trusted Entry job log. Any
    trusted release ends its claim, but only a plan handoff accepts one. Reject
    ambiguous matches instead of accepting another run's plan.
    """
    from factory_review_policy import controller_comment_bodies

    prefix, worker_re = re.escape(MARKER_PREFIX), re.escape(worker)
    claim = re.compile(
        rf"<!-- {prefix}-factory-controller-claim-v1:issue-{issue}:{worker_re}:"
        r"(?P<epoch>\d{10})(?P<fields>[^>]*) -->"
    )
    ends = sorted(
        (int(row["epoch"]), release_end(row)) for row in releases if str(row["worker"]) == worker
    )
    claims: list[tuple[int, int]] = []
    current: list[int] = []
    seen: set[str] = set()

    def end_runs(before: int | None) -> None:
        """Let every release recorded before this claim end the run it belongs to."""
        while ends and (before is None or ends[0][0] < before):
            epoch, end = ends.pop(0)
            index = unique_release_index(current, epoch)
            if index is not None:
                started = current.pop(index)
                if end == "handoff":
                    claims.append((started, epoch))

    for body in controller_comment_bodies(comments):
        first = body.partition("\n")[0]
        match = claim.fullmatch(first)
        if match is None or first in seen:
            continue
        seen.add(first)
        end_runs(int(match["epoch"]))
        if "action=split" in match["fields"].split(":"):
            current.append(int(match["epoch"]))
        else:
            current.clear()
    end_runs(None)
    if not claims:
        return None

    wrapper = re.compile(
        rf"(?P<at>\d{{4}}-\d\d-\d\dT[0-9:.]+Z) \[factory:{worker_re}\]"
        r"(?:\[[^\]\r\n]+\])* (?P<message>.*)"
    )
    plan_line = re.compile(r"FACTORY_SPLIT_PLAN: (?P<plan>\{.*\})")
    handoff_line = re.compile(
        rf"released issue #{issue} to factory:unowned at factory:[a-z-]+ \(split-plan-handoff\)"
    )
    plans: list[tuple[int, object]] = []
    handoffs: list[int] = []
    for line in _ANSI.sub("", log).splitlines():
        match = wrapper.fullmatch(line)
        if match is None:
            continue
        try:
            at = int(datetime.fromisoformat(match["at"]).timestamp())
        except ValueError:
            continue
        if plan := plan_line.fullmatch(match["message"]):
            try:
                plans.append((at, json.loads(plan["plan"])))
            except ValueError:
                continue
        elif handoff_line.fullmatch(match["message"]):
            handoffs.append(at)
    candidates = [
        Accepted(claim_at, released_at, plan)
        for claim_at, released_at in claims
        for plan_at, plan in plans
        for logged_at in handoffs
        if claim_at <= plan_at <= released_at <= logged_at
    ]
    return candidates[0] if len(candidates) == 1 else None


def failed_note(issue: int, worker: str, run: str, handoff: Accepted) -> str:
    return (
        f"<!-- {MARKER_PREFIX}-{_FAILED}:issue-{issue}:worker-{worker}:"
        f"claim-{handoff.claim_epoch}:handoff-{handoff.handoff_epoch}:run-{run} -->\n\n"
        "**Factory split:** an accepted plan could not be confirmed in the store. "
        "A new split run may be requested without spending this plan attempt."
    )


def failed_receipt(body: str, issue: int) -> dict[str, str] | None:
    marker = re.fullmatch(
        rf"<!-- {re.escape(MARKER_PREFIX)}-{_FAILED}:issue-{issue}:"
        r"worker-(?P<worker>[1-9][0-9]*):claim-(?P<claim>\d{10}):"
        r"handoff-(?P<handoff>\d{10}):run-(?P<run>[1-9][0-9]*) -->",
        body.partition("\n")[0],
    )
    return marker.groupdict() if marker else None


def record_plan(
    record: Callable[[list[dict[str, Any]]], int],
    entry: dict[str, Any],
    *,
    note: Callable[[str], object] | None,
    issue: int,
    worker: str,
    run: str,
    handoff: Accepted | None,
) -> int:
    """Keep idempotent store insertion; a failed acknowledgement is not a used plan."""
    try:
        return record([entry])
    except Exception as error:
        # A committed plan with a lost acknowledgement is still protected by
        # the existing plan event key and the sweep's authoritative plan read.
        if handoff is not None and note is not None and run.isdecimal() and int(run) > 0:
            try:
                note(failed_note(issue, worker, run, handoff))
            except Exception as receipt_error:
                error.add_note(
                    f"split failure receipt unavailable ({type(receipt_error).__name__})"
                )
        raise
