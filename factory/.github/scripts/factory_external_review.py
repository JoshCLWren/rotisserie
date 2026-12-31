"""Record an outside agent's GitHub review as trusted factory evidence (#191).

Runs only in trusted Actions, inside the ledger's locked handoff of the
agent's review claim. The merge gate is unchanged: this writes the same
bot-authored approval, reviewer-model and acceptance records the local review
attestation writes, after the same checks.
"""

from __future__ import annotations

import importlib.util
import os
import re
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from types import ModuleType
from typing import Any


def load(name: str, filename: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(filename))
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_controller: ModuleType | None = None


def controller() -> ModuleType:
    global _controller
    if _controller is None:
        _controller = load("external_review_controller", "factory-review-controller.py")
    return _controller


def reviewer_identity(actor: str) -> str:
    token = re.sub(r"[^a-z0-9-]+", "-", actor.lower()).strip("-") or "agent"
    return f"external-{token}"[:89]


def declared_model(body: str, policy: ModuleType) -> str:
    models = policy.model_trailer_models(body)
    if len(models) != 1:
        raise ValueError("the review body needs exactly one 'Model: <your model id>' line")
    return str(next(iter(models)))


def record_summary(
    *,
    pr_number: int,
    head: str,
    actor: str,
    offer_at: str,
    evidence: str,
    stage: str | None,
    environment: Mapping[str, str],
) -> dict[str, Any]:
    """Verify a canonical owner summary before using the ordinary review recorder."""
    if environment.get("GITHUB_ACTIONS") != "true":
        raise RuntimeError("outside reviews are recorded only in trusted Actions")

    import factory_outside_approval as approvals
    import factory_outside_verdict as verdicts
    from factory_strict_pagination import strict_paged_records, strict_pr_commits

    ctrl = controller()
    owner = ctrl.REPO.split("/", 1)[0]
    if actor.lower() != owner.lower():
        raise ValueError("only the repository owner may use a same-account review summary")

    offered = datetime.fromisoformat(offer_at)
    comments = strict_paged_records(ctrl.repo_fetch, f"issues/{pr_number}/comments")
    summaries = [
        comment
        for comment in comments
        if (comment.get("user") or {}).get("login") == actor
        and verdicts.owner_authored(comment, owner)
        and comment.get("created_at")
        and datetime.fromisoformat(comment["created_at"]) >= offered
        and re.search(rf"\b{re.escape(head)}\b", str(comment.get("body") or ""), re.IGNORECASE)
    ]
    marker_prefix = ctrl._review_policy.MARKER_PREFIX
    reviews = [
        row for row in strict_paged_records(ctrl.repo_fetch, f"pulls/{pr_number}/reviews")
        if (row.get("user") or {}).get("login") == actor and verdicts.owner_authored(row, owner)
        and row.get("commit_id") == head
        and row.get("state") in {"COMMENTED", "APPROVED", "CHANGES_REQUESTED"}
        and datetime.fromisoformat(row["submitted_at"]) >= offered
    ]
    comment_reviews = [row for row in reviews if row["state"] == "COMMENTED"]
    kwargs = {"head": head, "owner": owner, "marker_prefix": marker_prefix}
    review_summary = verdicts.latest(comment_reviews, [], **kwargs)
    issue_summary = verdicts.latest([], summaries, **kwargs)
    if (
        review_summary and issue_summary and review_summary["at"] == issue_summary["at"]
        and review_summary["verdict"] != issue_summary["verdict"]
    ):
        raise ValueError("review and issue summaries have ambiguous order")
    summary = verdicts.latest(comment_reviews, summaries, **kwargs)
    formal = max(
        (row for row in reviews if row["state"] != "COMMENTED"),
        key=lambda row: (datetime.fromisoformat(row["submitted_at"]), int(row["id"])),
        default=None,
    )
    if formal is not None:
        formal_time = datetime.fromisoformat(formal["submitted_at"])
        summary_time = datetime.fromisoformat(summary["at"]) if summary else None
        if summary_time == formal_time:
            raise ValueError("formal review and summary have ambiguous order")
        if summary_time is None or formal_time > summary_time:
            if "#" in evidence and evidence != formal.get("html_url"):
                raise ValueError("the evidence is not the claimant's latest decisive review")
            permitted = (
                {"factory:review", "factory:ci"} if formal["state"] == "APPROVED"
                else {"factory:review", "factory:changes-requested"}
            )
            if stage not in permitted:
                raise ValueError("the PR stage does not match the verified review")
            return record(
                pr_number=pr_number, head=head, actor=actor, review=formal, environment=environment,
            )
        # Summary evidence may route a newer finding to repair, never erase
        # a native change request by turning a later written yes into approval.
        if formal["state"] == "CHANGES_REQUESTED" and summary and summary["verdict"] == "approve":
            raise ValueError("a summary approval cannot override a formal change request")
    if not summary or ("#" in evidence and evidence != summary["url"]):
        raise ValueError("no current exact-head review summary by the claimant")

    if summary["verdict"] == "approve" and any(
        row.get("html_url") == summary["url"] for row in comment_reviews
    ):
        raise ValueError("a COMMENTED review is not formal approval evidence")
    body = summary["body"]
    model = declared_model(body, ctrl._review_policy)
    if not (approvals.substantive(model) or approvals.tool_identity(model)):
        raise ValueError("the review summary names no model id")
    models = approvals.commit_models(
        strict_pr_commits(ctrl.repo_fetch, pr_number, head=head)
    )
    if any(approvals.same_model(model, author) for author in models):
        raise ValueError("the review summary model authored a PR commit")
    if summary["verdict"] == "approve":
        approved = approvals.evaluate(ctrl.repo_fetch, pr_number, owner=owner, repo=ctrl.REPO)
        if not approved.approved or approved.head != head or approved.url != summary["url"]:
            raise ValueError(f"the exact-head outside approval is not valid: {approved.reason}")
        state = "APPROVED"
        stages = {"factory:review", "factory:ci", "factory:ready"}
    else:
        state = "CHANGES_REQUESTED"
        stages = {"factory:review", "factory:changes-requested"}
    if stage not in stages:
        raise ValueError("the PR stage does not match the verified review summary")
    return _record_verified(
        pr_number=pr_number,
        head=head,
        actor=actor,
        body=body,
        model=model,
        state=state,
        preserve_ready=stage == "factory:ready",
    )


def record(
    *,
    pr_number: int,
    head: str,
    actor: str,
    review: Mapping[str, Any],
    environment: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Validate one claimed review and publish its trusted records.

    Raises on any failed check, which rolls back the ledger handoff and keeps
    the agent's claim held.
    """
    env = os.environ if environment is None else environment
    if env.get("GITHUB_ACTIONS") != "true":
        raise RuntimeError("outside reviews are recorded only in trusted Actions")
    ctrl = controller()
    policy = ctrl._review_policy
    if str((review.get("user") or {}).get("login") or "") != actor:
        raise ValueError("the review was not written by the claimant")
    if review.get("commit_id") != head:
        raise ValueError("the review is not on the claimed head")
    state = str(review.get("state") or "").upper()
    if state not in {"APPROVED", "CHANGES_REQUESTED"}:
        raise ValueError("submit the review as Approve or Request changes")
    body = str(review.get("body") or "")
    model = declared_model(body, policy)
    return _record_verified(
        pr_number=pr_number, head=head, actor=actor, body=body, model=model, state=state
    )


def _record_verified(
    *,
    pr_number: int,
    head: str,
    actor: str,
    body: str,
    model: str,
    state: str,
    preserve_ready: bool = False,
) -> dict[str, Any]:
    ctrl = controller()
    policy = ctrl._review_policy
    pr = ctrl.pr_json(pr_number)
    if pr.get("headRefOid") != head or pr.get("state") != "OPEN" or pr.get("isDraft"):
        raise RuntimeError("the PR moved, closed or became a draft")
    if ctrl.active_factory_owner(ctrl.labels_of(pr)) is not None:
        raise RuntimeError("a factory worker owns the PR")
    exclusion = ctrl._review_exclusion.resolve(
        ctrl.repo_fetch,
        pr=pr_number,
        head=head,
        base_branch=str(pr.get("baseRefName") or ""),
        comments=ctrl.model_comment_bodies(pr_number),
        pull=pr,
    )
    if exclusion.source == ctrl._review_exclusion.INCOMPLETE_RE_AGE:
        raise ValueError("re-age lineage is incomplete; reviewer independence cannot be proven")
    # Unknown head authorship does not erase verified re-age contributors.
    unresolved = exclusion.source in ("unattributable", "unrecorded-worker")
    clash = ([a for a in exclusion.historical_authors if policy.same_actual_model(model, a)]
             if unresolved else exclusion.matches(model))
    if clash:
        raise ValueError(
            f"model {model} authored the current head ({clash[0]}); it cannot review it"
        )

    identity = reviewer_identity(actor)
    if state == "CHANGES_REQUESTED":
        ctrl.persist_repair_handoff(
            pr_number=pr_number,
            findings=body,
            reviewer=identity,
            note=f"Outside review by {actor} ({model}) requested changes.",
        )
        return {
            "pr": pr_number,
            "head": head,
            "verdict": "repair",
            "next": "factory:changes-requested",
        }

    provenance = ctrl.reconcile_provenance(pr_number=pr_number, expected_head=head)
    if provenance.get("status") not in {"attested", "already-attested"} and not (
        unresolved and provenance.get("status") == "released-unattested"
    ):
        raise RuntimeError("exact-head authorship is unavailable")
    issue, non_closing = ctrl.linked_issue_mode_for_pr(pr_number, str(pr.get("headRefName") or ""))
    if issue is None:
        raise ValueError("the PR links no issue whose acceptance the review can attest")
    issue_body = ctrl.target_json(issue)["body"]
    changed = ctrl.run_gh(
        ["pr", "diff", str(pr_number), "--repo", ctrl.REPO, "--name-only"]
    ).stdout.splitlines()
    report = ctrl.issue_acceptance.report_from_text(body)
    errors = ctrl.issue_acceptance.validate(
        report, issue, head, issue_body, changed, non_closing=non_closing
    )
    if errors:
        raise ValueError(
            "the review's FACTORY_ACCEPTANCE_V1 report is invalid: " + "; ".join(errors)
        )
    delivery = ctrl.implementation_delivery_gate(pr_number, head, issue_body)
    if delivery["decision"] != "pass":
        raise RuntimeError("implementation delivery gate: " + delivery["reason"])

    latest = ctrl.pr_json(pr_number)
    if (
        latest.get("headRefOid") != head
        or latest.get("state") != "OPEN"
        or latest.get("isDraft")
        or ctrl.active_factory_owner(ctrl.labels_of(latest)) is not None
        or ctrl.target_json(issue).get("body") != issue_body
    ):
        raise RuntimeError("the PR or its issue changed while the review was checked")
    approval = policy.review_marker(
        pr=pr_number, head=head, reviewer=identity, producer=None, verdict="approve"
    )
    excerpt = ctrl.redact_review_text(body)[:7000]
    comments = [
        approval + f"\nOutside review: {actor} ({model})\n" + excerpt
        + ctrl.issue_acceptance.deferred_note(issue_body),
        policy.reviewer_model_marker(
            pr=pr_number, head=head, reviewer_model=model, reviewer_agent=identity
        ),
        ctrl.issue_acceptance.marker(issue, head, issue_body),
    ]
    for comment in comments:
        ctrl.run_gh(["issue", "comment", str(pr_number), "--repo", ctrl.REPO, "--body", comment])
    next_stage = "factory:ready" if preserve_ready else "factory:ci"
    if not preserve_ready:
        ctrl.replace_factory_labels(pr_number, "factory:unowned", next_stage)
    return {"pr": pr_number, "head": head, "verdict": "approve", "next": next_stage}
