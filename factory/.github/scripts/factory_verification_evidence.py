"""Fail-closed policy for evidence-only issue completion (#367).

All context and observations must come from the trusted controller, never
from model stdout or a worker-authored comment. This module does not grant a
lease, fetch checks, persist outcomes, mutate GitHub, or close an issue.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from factory_acceptance_criteria import criteria
from factory_post_merge_closure_policy import (
    PROTECTED_ISSUES,
    _issue_is_acceptance_parent,
    eligibility,
)

_TYPE = re.compile(
    r"(?im)^[ \t]*(?:\*\*)?(?:issue|deliverable|work)[ \t]+type[ \t]*:"
    r"(?:\*\*)?[ \t]*(?:\*\*)?([a-z][a-z-]*)(?:\*\*)?[ \t]*$"
)
_SHA = re.compile(r"[0-9a-f]{40}")
Status = Literal["verified", "unverified", "implementation-required", "capability-blocked"]


def is_verification_only(body: str) -> bool:
    """Require one explicit type; ordinary and conflicting declarations fail closed."""
    declarations = _TYPE.findall(body)
    return len(declarations) == 1 and declarations[0].lower() in {
        "acceptance-only", "investigation",
    }


@dataclass(frozen=True)
class VerificationContext:
    """Fresh authoritative issue, revision, lease and closure-policy snapshot."""

    repo: str
    issue: int
    body: str
    revision: str
    labels: tuple[str, ...]
    claim_id: str
    action: str
    worker: str
    claim_current: bool
    prerequisites_complete: bool
    closure_authorized: bool
    partial_pr: int | None = None


@dataclass(frozen=True)
class PriorDelivery:
    """Controller-observed merge provenance, not a claimed PR number from a model."""

    repo: str
    pr: int
    merge_revision: str
    verified_revision: str
    merged: bool
    ancestor: bool
    reviewed_head: str


@dataclass(frozen=True)
class Observation:
    """An independently corroborated criterion result at an immutable revision."""

    repo: str
    issue: int
    issue_digest: str
    revision: str
    claim_id: str
    criterion: str
    verifier: str
    environment: Literal["checkout", "ci", "deployed"]
    result: Literal["pass", "fail", "unavailable"]
    check_ref: str
    evidence: str


@dataclass(frozen=True)
class Decision:
    """Verification disposition, not execution success or delivery/merge credit."""

    status: Status
    reason: str


def verification_criteria(body: str):
    """Use the explicit acceptance rubric, not the machine-check declaration itself."""
    sections = re.findall(r"(?im)^#{1,6}[ \t]+Acceptance criteria[ \t]*$([\s\S]*?)(?=^#{1,6}[ \t]+|\Z)", body)
    if len(sections) != 1 or not sections[0].strip():
        raise ValueError("missing explicit acceptance criteria")
    return criteria("## Acceptance criteria\n" + sections[0])


def decide(
    context: VerificationContext,
    observations: Sequence[Observation],
    *,
    prior_delivery: PriorDelivery | None = None,
) -> Decision:
    """Require current authorization and independent evidence for every criterion.

    The caller must resolve the live lease, dependencies, protected/owner gates,
    revision, and trusted check results before calling. A verified decision is
    only a prerequisite for an authorized closure; it is not a mutation token.
    """
    def refuse(reason: str) -> Decision:
        return Decision("unverified", reason)

    if not is_verification_only(context.body):
        from factory_partial_reconciliation import executable

        if (not context.partial_pr or prior_delivery is None
                or prior_delivery.pr != context.partial_pr or not executable(context.body)):
            return refuse("issue has no authorized verification or partial-delivery contract")
    if (context.issue in PROTECTED_ISSUES or eligibility.is_manual_only(context.body)
            or _issue_is_acceptance_parent(list(context.labels), context.body)):
        return refuse("protected or human-controlled issue")
    if (context.action != "verify" or not context.claim_current
            or not context.claim_id or not context.worker or not context.closure_authorized):
        return refuse("missing current authorized verification claim")
    if not context.prerequisites_complete:
        return refuse("open or unreadable dependencies")
    if (context.issue <= 0 or not context.repo or not _SHA.fullmatch(context.revision)):
        return refuse("invalid authoritative identity or revision")
    if prior_delivery is not None and (
        prior_delivery.repo != context.repo or prior_delivery.pr <= 0
        or not _SHA.fullmatch(prior_delivery.merge_revision)
        or prior_delivery.verified_revision != context.revision
        or not _SHA.fullmatch(prior_delivery.reviewed_head)
        or not prior_delivery.merged or not prior_delivery.ancestor
    ):
        return refuse("prior delivery lacks an authorized reviewed head or verified merge ancestry")
    try:
        rubric = verification_criteria(context.body)
    except ValueError:
        return refuse("missing acceptance criteria")
    if not rubric:
        return refuse("missing acceptance criteria")
    expected = {f"A{index}": item for index, item in enumerate(rubric, 1)}
    revision_digest = hashlib.sha256(context.body.encode("utf-8")).hexdigest()
    seen: set[str] = set()
    results: set[str] = set()
    for observation in observations:
        if (
            (observation.repo, observation.issue, observation.issue_digest,
             observation.revision, observation.claim_id)
            != (context.repo, context.issue, revision_digest,
                context.revision, context.claim_id)
        ):
            return refuse("stale or foreign evidence")
        if observation.criterion not in expected or observation.criterion in seen:
            return refuse("unknown or duplicate criterion")
        if not observation.verifier or observation.verifier == context.worker:
            return refuse("verification must be independently corroborated")
        if (not observation.check_ref.strip() or not observation.evidence.strip()
                or observation.environment not in {"checkout", "ci", "deployed"}
                or observation.result not in {"pass", "fail", "unavailable"}):
            return refuse("missing or invalid check evidence")
        if (expected[observation.criterion].verify_after_merge
                and observation.environment != "deployed"):
            return refuse("deployed criterion requires deployed evidence")
        seen.add(observation.criterion)
        results.add(observation.result)
    if "fail" in results:
        return Decision("implementation-required", "observed failing criterion")
    if "unavailable" in results:
        return Decision("capability-blocked", "required check or environment unavailable")
    if seen != expected.keys():
        return refuse("missing evidence for one or more criteria")
    return Decision("verified", "all criteria independently verified at current revision")
