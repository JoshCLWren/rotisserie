"""Retry cooling and the item-loop breaker on the dispatcher's pool pass.

Each held candidate gets its reason in the assignment trace, so the dispatcher's
``none`` summary names it. Targeted and operator-forced passes skip this step.
``review retries cooling for the current commit`` reads the same trusted retry markers the
controller already parsed, so repeated failed claims on one unchanged head cool
down without touching unrelated PRs or models.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

import factory_assign_trace as trace
import factory_incident as incident
from factory_work_policy_backlog import LOOP_HOLD_KEY, LOOP_HOLDS
from factory_work_policy_base import (
    FACTORY_NO_DIFF_RETRY_LIMIT,
    FACTORY_NO_DIFF_RETRY_RESET_SECONDS,
    FACTORY_REVIEW_FAILURE_COOLDOWN_SECONDS,
    INFRASTRUCTURE_REVIEW_FAILURE_REASONS,
    REVIEW_RETRY_STAGES,
    TRANSIENT_REVIEW_FAILURE_REASONS,
    is_factory_managed_pr,
    labels_of,
    stage_of,
)
from factory_work_policy_priority import OVERRIDE_LABEL

PARKED_LABEL = "factory:parked"
# Wakeups dispatch targeted runs with the workflow token; only a person ends a park.
AUTOMATIC = frozenset({"github-actions[bot]"})
# Same ceiling as the store's pre-session churn: retries slow to one per six
# hours instead of stopping, so a recovered provider reaches the PR without an
# owner relabeling it or a second retry scheduler.
REVIEW_RETRY_MAX_COOLDOWN_SECONDS = 6 * 3600
_EXPONENT_CAP = 16
# Infrastructure failures (timeouts, unparseable output) say nothing about the
# PR, so they need this many times the strict retry limit before any hold, and
# the hold never exceeds this many base cooldowns: a different model gets the
# head back within the hour while a true retry loop still cools.
INFRASTRUCTURE_LIMIT_FACTOR = 3
INFRASTRUCTURE_MAX_COOLDOWN_FACTOR = 2


@dataclass(frozen=True)
class ReviewCooling:
    """An active cooldown for review retries on the current commit and the evidence behind it."""

    count: int
    last_reason: str
    until: int

    def text(self, head: str) -> str:
        short = head[:12] or "unknown head"
        return (
            f"review retries cooling for the current commit: {self.count} failed claims at "
            f"{short}; last {self.last_reason}"
        )


def transient_review_cooling(
    attempts: Iterable[Any] | None,
    *,
    pr_number: int,
    head_sha: str,
    stage: str | None,
    now_epoch: int,
    limit: int = FACTORY_NO_DIFF_RETRY_LIMIT,
    base_seconds: int = FACTORY_REVIEW_FAILURE_COOLDOWN_SECONDS,
    window_seconds: int = FACTORY_NO_DIFF_RETRY_RESET_SECONDS,
) -> ReviewCooling | None:
    """The active cooldown for this current commit and stage; None allows a retry.

    Only trusted markers the caller already parsed count, and only those pinned
    to ``head_sha`` and ``stage``. A head-change diagnosis therefore applies to
    the head the worker compared: one recorded at an older head never suppresses
    the genuinely new one, while one reported at the current head is an
    infrastructure failure and counts. The cooldown starts at ``base_seconds``
    and doubles for each further failure up to six hours.
    """
    current = head_sha.strip().lower()
    if not current or not stage or stage not in REVIEW_RETRY_STAGES:
        return None
    cutoff = now_epoch - window_seconds
    matched = [
        attempt
        for attempt in attempts or ()
        if attempt.kind == "pr"
        and attempt.number == pr_number
        and attempt.sha == current
        and attempt.stage == stage
        and attempt.reason in TRANSIENT_REVIEW_FAILURE_REASONS
        and cutoff < attempt.epoch <= now_epoch
    ]
    infra = [a for a in matched if a.reason in INFRASTRUCTURE_REVIEW_FAILURE_REASONS]
    strict = [a for a in matched if a.reason not in INFRASTRUCTURE_REVIEW_FAILURE_REASONS]
    holds = [
        hold
        for hold in (
            _hold(strict, max(limit, 1), base_seconds, REVIEW_RETRY_MAX_COOLDOWN_SECONDS, now_epoch),
            _hold(
                infra,
                max(limit, 1) * INFRASTRUCTURE_LIMIT_FACTOR,
                base_seconds,
                min(base_seconds * INFRASTRUCTURE_MAX_COOLDOWN_FACTOR, REVIEW_RETRY_MAX_COOLDOWN_SECONDS),
                now_epoch,
            ),
        )
        if hold is not None
    ]
    return max(holds, key=lambda hold: hold.until) if holds else None


def _hold(
    matched: list[Any], limit: int, base_seconds: int, ceiling: int, now_epoch: int
) -> ReviewCooling | None:
    if len(matched) < limit:
        return None
    last = max(matched, key=lambda attempt: (attempt.epoch, attempt.reason))
    cooldown = min(base_seconds * 2 ** min(len(matched) - limit, _EXPONENT_CAP), ceiling)
    until = last.epoch + cooldown
    return ReviewCooling(len(matched), last.reason, until) if now_epoch < until else None


def _review_cooling(
    candidates: list[Any],
    prs: Iterable[Mapping[str, Any]],
    attempts: Iterable[Any] | None,
    now_epoch: int | None,
) -> dict[int, str]:
    """Marker-backed current-commit cooling; store-independent and PR-scoped."""
    moments = int(time.time()) if now_epoch is None else int(now_epoch)
    pr_heads = {int(pr["number"]): str(pr.get("headRefOid") or "") for pr in prs}
    found: dict[int, str] = {}
    for candidate in candidates:
        if candidate.kind != "pr":
            continue
        head = pr_heads.get(candidate.number, "")
        cooling = transient_review_cooling(
            attempts,
            pr_number=candidate.number,
            head_sha=head,
            stage=candidate.stage or "factory:review",
            now_epoch=moments,
        )
        if cooling is not None:
            found[candidate.number] = cooling.text(head)
    return found


@lru_cache(maxsize=64)
def _pinned_comparison(repo: str, path: str) -> Any:
    from factory_self_heal import GhCli

    return GhCli(repo).api(path)


def reasons(
    repo: str,
    candidates: list[Any],
    prs: Iterable[Mapping[str, Any]],
    *,
    attempts: Iterable[Any] | None = None,
    now_epoch: int | None = None,
) -> dict[int, str]:
    """Why each held candidate is held; a failed store read holds nothing."""
    prs = list(prs)
    try:
        from factory_state_operations import holds

        pr_heads = {int(pr["number"]): str(pr.get("headRefOid") or "") for pr in prs}
        heads = {
            c.number: (pr_heads.get(c.number, ""), c.stage or "factory:review")
            for c in candidates
            if c.kind == "pr"
        }
        issues = frozenset(c.number for c in candidates if c.kind == "issue")
        exempt = frozenset(c.number for c in candidates if c.override or c.incident)
        found = dict(holds(repo, heads, issues, exempt))
    except Exception as exc:  # noqa: BLE001 - advisory holds never block the pool
        print(
            f"[factory-controller] store retry read deferred ({type(exc).__name__})",
            file=sys.stderr,
        )
        found = {}
    # Trusted marker evidence is independent of the store; apply it either way.
    # A store park or loop breaker reason is stronger and stays first.
    for number, why in _review_cooling(candidates, prs, attempts, now_epoch).items():
        found.setdefault(number, why)
    # Broad issue/branch matches only discover pairs. Do not trust the duplicate
    # label: it can describe a previous head or an unrelated slice.
    from factory_duplicate_reconciliation import decisions, protected
    from factory_self_heal import GhCli
    from factory_state_labels import duplicate_groups

    groups = duplicate_groups(prs)
    if groups and any(c.kind == "pr" for c in candidates):
        live = GhCli(repo).api

        def read(path: str) -> Any:
            return _pinned_comparison(repo, path) if path.startswith("compare/") else live(path)

        rivals = decisions(prs, groups, read)
        for pr in prs:
            number = int(pr["number"])
            if number in rivals and not protected(pr):
                found.setdefault(number, f"competing implementation on PR #{rivals[number].keeper}")
    return found


def reader(
    repo: str,
    prs: Iterable[Mapping[str, Any]],
    *,
    attempts: Iterable[Any] | None = None,
    now_epoch: int | None = None,
) -> Callable[[list[Any]], dict[int, str]]:
    """A hold reader for ``factory_ready.pool`` that names each hold in the trace."""

    def read(candidates: list[Any]) -> dict[int, str]:
        found = reasons(repo, candidates, prs, attempts=attempts, now_epoch=now_epoch)
        for reason in sorted(set(found.values())):
            numbers = sorted(number for number, why in found.items() if why == reason)
            print(f"[factory-controller] {reason}: {numbers}", file=sys.stderr)
        for candidate in candidates:
            if candidate.number in found:
                trace.skip(candidate.number, found[candidate.number])
        return found

    return read


def apply(repo: str, candidates: list[Any], prs: Iterable[Mapping[str, Any]]) -> list[Any]:
    """Drop every held candidate; a failed store read holds nothing."""
    found = reader(repo, prs)(candidates)
    return [c for c in candidates if c.number not in found]


def stamp(
    repo: str,
    prs: list[dict[str, Any]],
    issues: Iterable[Mapping[str, Any]] = (),
    incidents: Mapping[int, int] | None = None,
) -> list[dict[str, Any]]:
    """Mark each PR the loop breaker holds, so backlog limits skip it; a failed read marks none.

    An active incident's PRs are never marked: owner-directed work is not throttled.
    """
    heads = {
        int(pr["number"]): (
            str(pr.get("headRefOid") or ""),
            stage_of(labels_of(pr)) or "factory:review",
        )
        for pr in prs
        if is_factory_managed_pr(pr)
    }
    if not heads:
        return prs
    try:
        from factory_state_operations import holds

        exempt = frozenset(
            int(pr["number"]) for pr in prs if OVERRIDE_LABEL in labels_of(pr)
        ) | incident.incident_prs(prs, incident.active(issues, incidents))
        found = holds(repo, heads, frozenset(), exempt, loop_only=True)
    except Exception as exc:  # noqa: BLE001 - a failed read keeps the old backlog count
        print(
            f"[factory-controller] loop hold read deferred ({type(exc).__name__})",
            file=sys.stderr,
        )
        return prs
    held = {number: why for number, why in found.items() if why in LOOP_HOLDS}
    return [
        {**pr, LOOP_HOLD_KEY: held[int(pr["number"])]} if int(pr["number"]) in held else pr
        for pr in prs
    ]


def released(repo: str, candidate: Any, prs: Iterable[Mapping[str, Any]]) -> bool:
    """A targeted or forced run on a parked PR ends the park; always True so callers can chain.

    The release goes to the store first; ``factory:parked`` goes with it. Only runs
    after the release count toward a new park. A failed write ends nothing.
    """
    if getattr(candidate, "kind", "") != "pr" or os.environ.get("GITHUB_ACTOR") in AUTOMATIC:
        return True
    pr = next((row for row in prs if int(row["number"]) == candidate.number), None)
    head = str((pr or {}).get("headRefOid") or "")
    try:
        from factory_turso_loops import release

        ended = release(repo, candidate.number, head, os.environ.get("GITHUB_RUN_ID", "local"))
    except Exception as exc:  # noqa: BLE001 - a failed release keeps the park, never the run
        print(f"[factory-controller] park release deferred ({type(exc).__name__})", file=sys.stderr)
        return True
    if ended:
        import factory_self_heal_rules as rules

        body = rules.comment_body(
            kind=rules.LOOP_RELEASED, pr=candidate.number, head=head or "none",
            ref=f"run-{os.environ.get('GITHUB_RUN_ID', 'local')}",
            text=f"An owner-directed run on #{candidate.number} ended its park; "
            "only later runs count toward a new one.",
        )
        subprocess.run(
            ["gh", "api", "--method", "POST", f"repos/{repo}/issues/{candidate.number}/comments",
             "-f", f"body={body}"],
            capture_output=True, text=True, timeout=60, check=False,
        )
    if ended and pr is not None and PARKED_LABEL in labels_of(pr):
        subprocess.run(
            ["gh", "api", "--method", "DELETE",
             f"repos/{repo}/issues/{candidate.number}/labels/{PARKED_LABEL.replace(':', '%3A')}"],
            capture_output=True, text=True, timeout=60, check=False,
        )
    if ended:
        print(f"[factory-controller] released the park on PR #{candidate.number}", file=sys.stderr)
    return True
