"""Durable PR-level approval (issue #886).

Approval belongs to the PR, not the head SHA: it survives rebase, main
sync, conflict repair, and CI repair. Only an explicit later trusted
rejection reopens review. Mechanical gates (current-head CI, mergeability,
exact-head merge fencing) stay current-head facts.
"""

from __future__ import annotations

import re
from types import SimpleNamespace

import pytest

import factory_approval
import factory_merge_authority
import factory_merge_guard
import factory_review_policy

HEAD = "a" * 40
REVIEWED = "b" * 40
PR = 42


def review(
    state: str = "APPROVED",
    *,
    login: str = "RotisserieOven",
    commit: str = REVIEWED,
    at: str = "2026-12-24T00:00:00Z",
    review_id: int = 1,
    body: str = "Source review.\nModel: meta/muse-spark-1.3",
) -> dict:
    return {
        "id": review_id,
        "user": {"login": login},
        "state": state,
        "commit_id": commit,
        "submitted_at": at,
        "body": body,
    }


def state(rows: list[dict], **kwargs: object) -> dict | None:
    return factory_approval.pr_level_review_state(
        rows, author_login="writer", **kwargs  # type: ignore[arg-type]
    )


def test_approval_survives_head_change_and_names_reviewed_sha() -> None:
    found = state([review()])
    assert found is not None
    assert found["approved"] is True
    assert found["reviewed_sha"] == REVIEWED
    assert found["reviewed_sha"] != HEAD
    assert found["review_id"] == 1
    assert found["provider"] == "meta"
    assert found["model"] == "muse-spark-1.3"
    assert found["submitted_at"] == "2026-12-24T00:00:00Z"


def test_later_rejection_reopens_and_later_approval_restores() -> None:
    rows = [
        review(),
        review(
            "CHANGES_REQUESTED", at="2026-12-24T01:00:00Z", review_id=2, commit=HEAD
        ),
    ]
    found = state(rows)
    assert found is not None and found["approved"] is False
    rows.append(review(at="2026-12-24T02:00:00Z", review_id=3, commit=HEAD))
    found = state(rows)
    assert found is not None and found["approved"] is True
    assert found["reviewed_sha"] == HEAD


def test_dismissal_invalidates_approval() -> None:
    rows = [review(), review("DISMISSED", at="2026-12-24T01:00:00Z", review_id=2)]
    found = state(rows)
    assert found is not None and found["approved"] is False


def test_commented_never_elevates_and_never_vetoes() -> None:
    assert state([review("COMMENTED")]) is None
    rows = [review(), review("COMMENTED", at="2026-12-24T01:00:00Z", review_id=2)]
    found = state(rows)
    assert found is not None and found["approved"] is True


def test_self_approval_and_missing_author_fail_closed() -> None:
    assert (
        factory_approval.pr_level_review_state(
            [review(login="writer")], author_login="writer", reviewer="writer"
        )
        is None
    )
    assert factory_approval.pr_level_review_state([review()], author_login=None) is None
    assert state([review(login="someone-else")]) is None


def test_named_contributor_model_blocks_independence() -> None:
    assert state([review()], contributor_models=["muse-spark-1.3"]) is None
    assert state([review()], contributor_models=["gpt-6.2-astra"]) is not None
    unnamed = review(body="Source review, no model named.")
    assert state([unnamed], contributor_models=["muse-spark-1.3"]) is not None


def _fetch(rows: list[dict]):
    def fetch(path: str) -> object:
        if "/reviews?" in path:
            return rows if path.endswith("page=1") else []
        return {"user": {"login": "writer"}}

    return fetch


def test_rest_reader_approves_prior_reviewed_sha() -> None:
    found = factory_approval.formal_pr_approval("acme/widgets", PR, _fetch([review()]))
    assert found is not None and found["approved"] is True
    assert factory_approval.formal_head_approval(
        "acme/widgets", PR, HEAD, _fetch([review()])
    )


def test_rest_reader_rejects_malformed_or_duplicate_history() -> None:
    duplicate = [review(), review(at="2026-12-24T01:00:00Z")]
    assert factory_approval.formal_pr_approval("acme/widgets", PR, _fetch(duplicate)) is None
    malformed = [review(), review("CHANGES_REQUESTED", review_id=2, at="not-a-time")]
    assert factory_approval.formal_pr_approval("acme/widgets", PR, _fetch(malformed)) is None


def _controller(mechanical: dict, approval_state: dict | None) -> SimpleNamespace:
    return SimpleNamespace(
        REPO="acme/widgets",
        HEAD_RE=re.compile(r"^[0-9a-f]{40}$"),
        factory_merge_guard=factory_merge_guard,
        pr_json=lambda _n: {
            "state": "OPEN",
            "isDraft": False,
            "headRefOid": HEAD,
            "headRefName": "factory/1-2-x",
            "body": "",
            "labels": [{"name": "factory"}, {"name": "factory:ready"}],
        },
        labels_of=lambda pr: {label["name"] for label in pr["labels"]},
        outside_claim=lambda *_a: None,
        producer_worker_from_pr=lambda **_k: "1",
        review_comment_bodies=lambda _n: [],
        model_comment_bodies=lambda _n: [],
        _carry=SimpleNamespace(approval=lambda *_a, **_k: (set(), [])),
        exact_head_provenance=lambda **_k: ({"1"}, True),
        review_eligibility=lambda *_a, **_k: SimpleNamespace(
            eligible=False, cleared_agents=(), reason="no exact-head review"
        ),
        head_has_authorized_approval=lambda **_k: False,
        _outside_approval=SimpleNamespace(authorization=lambda *_a, **_k: None),
        mechanical_merge_gate=lambda *_a, **_k: mechanical,
        pr_level_approval=lambda _n: approval_state,
    )


APPROVED_STATE = {
    "status": "approved",
    "approved": True,
    "reviewer": "rotisserieoven",
    "review_id": 1,
    "reviewed_sha": REVIEWED,
    "submitted_at": "2026-12-24T00:00:00Z",
    "provider": "meta",
    "model": "muse-spark-1.3",
}


def test_merge_authority_carries_approval_across_maintenance() -> None:
    controller = _controller({"decision": "pass", "reason": "ok"}, APPROVED_STATE)
    result = factory_merge_authority.evaluate(controller, PR, HEAD)
    assert result["authorized"] is True
    assert result["approval_state"]["reviewed_sha"] == REVIEWED
    assert result["approval_state"]["merge_sha"] == HEAD


def test_red_ci_blocks_merge_then_green_needs_no_repeat_review() -> None:
    red = {"decision": "deny", "reason": "required checks failed"}
    result = factory_merge_authority.evaluate(_controller(red, APPROVED_STATE), PR, HEAD)
    assert result["authorized"] is False
    green = {"decision": "pass", "reason": "ok"}
    result = factory_merge_authority.evaluate(_controller(green, APPROVED_STATE), PR, HEAD)
    assert result["authorized"] is True


def test_conflict_or_behind_base_blocks_merge_despite_approval() -> None:
    conflict = {"decision": "deny", "reason": "merge conflict with base"}
    result = factory_merge_authority.evaluate(
        _controller(conflict, APPROVED_STATE), PR, HEAD
    )
    assert result["authorized"] is False


def test_later_rejection_blocks_merge() -> None:
    rejected = {**APPROVED_STATE, "status": "changes_requested", "approved": False}
    green = {"decision": "pass", "reason": "ok"}
    result = factory_merge_authority.evaluate(_controller(green, rejected), PR, HEAD)
    assert result["authorized"] is False
    assert "reopened" in result["reason"]


def test_stale_head_at_merge_is_rejected() -> None:
    green = {"decision": "pass", "reason": "ok"}
    result = factory_merge_authority.evaluate(
        _controller(green, APPROVED_STATE), PR, REVIEWED
    )
    assert result["authorized"] is False
    assert "head changed" in result["reason"]


def _rest_controller(
    reviews: list[dict], *, commit_message: str = "fix", comments: tuple[str, ...] = ()
) -> SimpleNamespace:
    """A controller that derives approval from REST, as the real one does."""
    controller = _controller({"decision": "pass", "reason": "ok"}, None)
    del controller.pr_level_approval
    controller.model_comment_bodies = lambda _n: list(comments)

    def repo_fetch(path: str) -> object:
        if path.startswith(f"pulls/{PR}/reviews"):
            return reviews if "page=1" in path or "page=" not in path else []
        if path == f"pulls/{PR}":
            return {"user": {"login": "writer"}}
        if path == f"commits/{REVIEWED}":
            return {"commit": {"message": commit_message}}
        raise AssertionError(f"unexpected fetch {path}")

    controller.repo_fetch = repo_fetch
    return controller


def _author_marker(model: str) -> str:
    return (
        f"<!-- {factory_review_policy.MARKER_PREFIX}-agent-model-author-v1:"
        f"pr-{PR}:head-{REVIEWED}:model-{model}:agent-43 -->"
    )


@pytest.mark.parametrize(
    "evidence",
    [
        {"commit_message": "fix\n\nModel: muse-spark-1.3"},
        {"comments": (_author_marker("muse-spark-1.3"),)},
    ],
    ids=["commit-trailer", "author-marker"],
)
def test_approval_by_the_author_model_does_not_authorize(evidence: dict) -> None:
    controller = _rest_controller([review()], **evidence)
    result = factory_merge_authority.evaluate(controller, PR, HEAD)
    assert result["authorized"] is False
    assert "authored the reviewed revision" in result["reason"]


def test_approval_by_another_model_survives_the_later_push() -> None:
    controller = _rest_controller([review()], commit_message="fix\n\nModel: claude-opus-5-6")
    result = factory_merge_authority.evaluate(controller, PR, HEAD)
    assert result["authorized"] is True
    assert result["approval_state"]["reviewed_sha"] == REVIEWED


def _later(state_name: str, association: str, body: str = "Please fix.") -> dict:
    row = review(
        state_name, login="JoshCLWren", at="2026-12-24T01:00:00Z", review_id=2, body=body
    )
    row["author_association"] = association
    return row


@pytest.mark.parametrize(
    "rejection",
    [
        _later("CHANGES_REQUESTED", "OWNER"),
        _later("COMMENTED", "OWNER", "Verdict: changes-requested"),
    ],
    ids=["changes-requested", "comment-verdict"],
)
def test_trusted_rejection_from_anyone_reopens_until_reapproved(rejection: dict) -> None:
    controller = _rest_controller([review(), rejection])
    assert factory_merge_authority.evaluate(controller, PR, HEAD)["authorized"] is False
    again = review(at="2026-12-24T02:00:00Z", review_id=3)
    controller = _rest_controller([review(), rejection, again])
    assert factory_merge_authority.evaluate(controller, PR, HEAD)["authorized"] is True


def test_untrusted_rejection_and_others_approval_decide_nothing() -> None:
    rejected = _later("CHANGES_REQUESTED", "NONE")
    found = state([review(), rejected])
    assert found is not None
    assert found["approved"] is True
    assert state([_later("APPROVED", "OWNER")]) is None
