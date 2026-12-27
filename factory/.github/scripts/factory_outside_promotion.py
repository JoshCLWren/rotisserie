"""PR-level native approval evidence for ready-label projection only."""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from typing import Any

import factory_approval
import factory_review_policy as policy
from factory_re_age_provenance import predecessor_models
from factory_approval_policy import _reviewer_pair, reviewer_for
from factory_strict_pagination import Fetch, strict_paged_records, strict_pr_commits

Veto = Callable[..., str]


def _later(row: dict[str, Any], approved_at: str, review_id: object = None) -> bool:
    stamp = row.get("submitted_at") or row.get("created_at")
    if stamp == approved_at and type(review_id) is int and type(row.get("id")) is int:
        return row["id"] > review_id
    return not isinstance(stamp, str) or stamp >= approved_at


def native_promotion(
    repo: str, pr: int, read: Fetch, *, later_veto: Veto
) -> dict[str, object] | None:
    """Return native projection evidence, or None to use the legacy outside lane.

    The caller shares a read snapshot for the duration of the projection.
    Neither this receipt nor the resulting label is merge authorization.
    """
    pull = read(f"pulls/{pr}")
    if not isinstance(pull, dict) or pull.get("state") != "open" or pull.get("draft"):
        return None
    head = str((pull.get("head") or {}).get("sha") or "")
    if not head:
        return None
    receipt: dict[str, object] = {"approved": False, "head": head}

    try:
        reviews = strict_paged_records(read, f"pulls/{pr}/reviews")
        user = pull.get("user")
        author = str(user.get("login") or "") if isinstance(user, dict) else ""
        selected = reviewer_for(author, repo=repo)
        # If the primary cannot approve, preserve the old fail-closed receipt
        # for its attempted native decision rather than fall back to a comment.
        # This fallback never grants approval: formal_pr_approval still uses
        # the same author-aware selector and refuses an unproven account.
        reviewer = selected if selected is not None else factory_approval.formal_reviewer().lower()
        if not any(
            isinstance(row.get("user"), dict)
            and str(row["user"].get("login") or "").lower() == reviewer
            and row.get("state") in {"APPROVED", "DISMISSED", "CHANGES_REQUESTED"}
            for row in reviews
        ):
            return None
        state = (
            factory_approval.formal_pr_approval(repo, pr, read) if selected is not None else None
        )
        if not state:
            return {**receipt, "reason": "native review history or account independence unproven"}
        approved_at = str(state.get("submitted_at") or "")
        model = str(state.get("model") or "")
        provider = state.get("provider")
        original = next((row for row in reviews if row.get("id") == state["review_id"]), {})
        receipt.update(
            reviewed_sha=state["reviewed_sha"],
            review_id=state["review_id"],
            login=state["reviewer"],
            model=model,
            provider=provider,
            url=str(original.get("html_url") or ""),
        )
        if not state["approved"]:
            return {**receipt, "reason": "latest trusted native review rejected this PR"}
        comments = strict_paged_records(read, f"issues/{pr}/comments")
        blocked = later_veto(
            [row for row in reviews if _later(row, approved_at, state["review_id"])],
            [row for row in comments if _later(row, approved_at)],
            head="",
            owner=repo.split("/", 1)[0],
            pr=pr,
        )
        if blocked:
            return {**receipt, "reason": blocked}
        # Read the complete contributor inventory even when identity is unknown:
        # missing identity is allowed, incomplete authority is not.
        authors = policy.known_author_models(policy.controller_comment_bodies(comments), pr=pr)
        authors.extend(predecessor_models(read, pr, pull))
        for commit in strict_pr_commits(read, pr, head=head, pull=pull):
            authors.extend(factory_approval.commit_trailer_models(commit["commit"]["message"]))
        reviewed = str(state["reviewed_sha"])
        if reviewed != head:
            original_commit = read(f"commits/{reviewed}")
            if (
                not isinstance(original_commit, dict)
                or original_commit.get("sha") != reviewed
                or not isinstance(original_commit.get("commit"), dict)
                or not isinstance(original_commit["commit"].get("message"), str)
            ):
                return {**receipt, "reason": "reviewed revision author evidence unreadable"}
            authors.extend(
                factory_approval.commit_trailer_models(original_commit["commit"]["message"])
            )
        # Reuse the native receipt's named-pair parser. A legacy model-only
        # token is not evidence of a provider; never reconstruct a prefix.
        normalized_model = policy.canonical_model_identity(model)
        if provider and normalized_model:
            for author in authors:
                pair = _reviewer_pair(f"Model: {author}")
                author_model = pair["model"]
                if (
                    pair["provider"] == provider
                    and author_model
                    and normalized_model == policy.canonical_model_identity(author_model)
                ):
                    return {**receipt, "reason": f"{provider}/{model} authored this PR"}
    except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError) as exc:
        return {**receipt, "reason": f"outside approval history incomplete: {exc}"}
    return {**receipt, "approved": True, "reason": "formal reviewer approval for this PR"}
