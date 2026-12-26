"""Regression coverage for reconciling board approvals on review-stage PRs."""

from __future__ import annotations

from types import ModuleType
from typing import Any

import pytest
from pytest import MonkeyPatch

from factory_review_policy import ReviewEligibility
from tests.ci_reconciliation_support import HEAD, PR_NUMBER, ci_pr_payload, load_review_controller

pytestmark = pytest.mark.usefixtures("readable_review_history")


def review_stage_payload() -> dict[str, Any]:
    """A PR the local board reviewed: it stays at factory:review, nothing moves it to ci."""
    payload = ci_pr_payload()
    payload["labels"] = [
        {"name": "factory"}, {"name": "factory:unowned"}, {"name": "factory:review"}
    ]
    return payload


def _green_review_stage(module: ModuleType, monkeypatch: MonkeyPatch, outside: object) -> list:
    writes: list = []
    monkeypatch.setattr(module, "pr_json", lambda _pr: review_stage_payload())
    monkeypatch.setattr(module, "outside_claim", lambda *_a: None)
    green = {"decision": "pass", "reason": "green"}
    monkeypatch.setattr(module, "required_checks_gate", lambda _pr: green)
    monkeypatch.setattr(module, "review_comment_bodies", lambda _pr: [])
    monkeypatch.setattr(module, "model_comment_bodies", lambda _pr: [])
    monkeypatch.setattr(module.factory_approval, "formal_pr_approval", lambda *_a: None)
    monkeypatch.setattr(module._outside_approval, "authorization", lambda *_a, **_k: outside)
    monkeypatch.setattr(module, "mechanical_merge_gate", lambda *_a: green)
    monkeypatch.setattr(module, "set_review_approval_visibility", lambda *_a: None)
    monkeypatch.setattr(module, "replace_factory_labels", lambda *a: writes.append(("labels", *a)))
    return writes


def test_a_board_approved_green_review_stage_pr_gets_its_formal_approval(
    monkeypatch: MonkeyPatch,
) -> None:
    """comic-pile#8136: a board reviewer's 'Verdict: approve' review at the exact head
    must reach the formal approval and factory:ready without anyone moving it to ci."""
    module = load_review_controller()
    writes = _green_review_stage(
        module, monkeypatch, {"approved": True, "head": HEAD, "model": "opencode-go/iceman"}
    )
    posted: list = []
    monkeypatch.setattr(
        module.factory_formal_post,
        "ensure",
        lambda _ctl, pr, head, approvers: posted.append((pr, head, sorted(approvers))) or True,
    )

    result = module.reconcile_ci_pr(PR_NUMBER)

    assert result["status"] == "ready"
    assert posted == [(PR_NUMBER, HEAD, ["opencode-go/iceman"])]
    assert writes == [("labels", PR_NUMBER, "factory:unowned", "factory:ready")]


def test_an_unapproved_review_stage_pr_is_left_alone(monkeypatch: MonkeyPatch) -> None:
    module = load_review_controller()
    writes = _green_review_stage(module, monkeypatch, None)
    monkeypatch.setattr(
        module.factory_formal_post, "ensure", lambda *_a: pytest.fail("no approval, no post")
    )

    assert module.reconcile_ci_pr(PR_NUMBER)["status"] == "skipped"
    assert writes == []


REJECTED_AT = "2026-12-26T20:00:00Z"


def _rejected(module: ModuleType, monkeypatch: MonkeyPatch, approved_at: str = "") -> None:
    """A trusted rejection (review 500) stands; the approving review 600 was submitted at
    ``approved_at``. Review ids alone never order the two."""
    monkeypatch.setattr(
        module.factory_approval,
        "formal_pr_approval",
        lambda *_a: {"approved": False, "status": "changes_requested", "review_id": 500,
                     "submitted_at": REJECTED_AT},
    )
    original = module._outside_approval.authorization

    def with_submission(*args, **kwargs):
        found = original(*args, **kwargs)
        if found and found.get("url", "").endswith("#pullrequestreview-600"):
            return {**found, "submission": {"source": "review", "at": approved_at, "id": 600}}
        return found

    monkeypatch.setattr(module._outside_approval, "authorization", with_submission)


def _approval(url: str = "https://x/pull/2001#pullrequestreview-600", **extra: str) -> dict:
    return {"approved": True, "head": HEAD, "model": "m", "url": url, **extra}


@pytest.mark.parametrize(
    ("outside", "approved_at"),
    [
        # Carried across a rebase by identical patch: not a review of this head.
        (_approval(carried_patch_id="p"), "2026-12-26T21:00:00Z"),
        # Submitted before the rejection, though its review id is higher.
        (_approval(), "2026-12-26T19:00:00Z"),
        # Not a review whose submission can be ordered against the rejection.
        (_approval(url="https://x/pull/2001#issuecomment-900"), "2026-12-26T21:00:00Z"),
    ],
)
def test_a_standing_rejection_is_not_revived_by_an_older_or_carried_approval(
    monkeypatch: MonkeyPatch, outside: dict, approved_at: str
) -> None:
    module = load_review_controller()
    writes = _green_review_stage(module, monkeypatch, outside)
    _rejected(module, monkeypatch, approved_at)
    monkeypatch.setattr(
        module.factory_formal_post, "ensure", lambda *_a: pytest.fail("rejection stands")
    )

    assert module.reconcile_ci_pr(PR_NUMBER)["status"] == "skipped"
    assert writes == []


def test_an_older_marker_approval_cannot_answer_a_standing_rejection(
    monkeypatch: MonkeyPatch,
) -> None:
    """The factory's own approval markers carry no submission order against a formal
    rejection, so with a rejection standing they never post a fresh approval."""
    module = load_review_controller()
    writes = _green_review_stage(module, monkeypatch, None)
    _rejected(module, monkeypatch)
    monkeypatch.setattr(module, "head_has_authorized_approval", lambda **_k: True)
    monkeypatch.setattr(
        module, "review_eligibility",
        lambda *_a, **_k: ReviewEligibility(
            eligible=True, status="eligible", author_models=(), qualifying=(), self_reviews=(),
            cleared_agents=(), reason="", author_unresolved=False),
    )
    monkeypatch.setattr(
        module.factory_formal_post, "ensure", lambda *_a: pytest.fail("rejection stands")
    )

    assert module.reconcile_ci_pr(PR_NUMBER)["status"] == "skipped"
    assert writes == []


def test_a_review_of_this_head_after_the_rejection_answers_it(monkeypatch: MonkeyPatch) -> None:
    module = load_review_controller()
    writes = _green_review_stage(module, monkeypatch, _approval())
    _rejected(module, monkeypatch, "2026-12-26T21:00:00Z")
    monkeypatch.setattr(module.factory_formal_post, "ensure", lambda *_a: True)

    assert module.reconcile_ci_pr(PR_NUMBER)["status"] == "ready"
    assert writes == [("labels", PR_NUMBER, "factory:unowned", "factory:ready")]


def test_unreadable_review_history_never_posts_an_approval(monkeypatch: MonkeyPatch) -> None:
    """No standing state because history could not be read is not 'no rejection'."""
    module = load_review_controller()
    writes = _green_review_stage(module, monkeypatch, _approval())
    history = module._serial.factory_review_history
    monkeypatch.setattr(history, "review_state_snapshot", lambda *_a: (False, None))
    monkeypatch.setattr(module, "head_has_authorized_approval", lambda **_k: True)
    monkeypatch.setattr(
        module.factory_formal_post, "ensure", lambda *_a: pytest.fail("history unreadable")
    )

    assert module.reconcile_ci_pr(PR_NUMBER)["status"] == "skipped"
    assert writes == []


def test_a_rejection_seen_on_the_second_read_still_stands(monkeypatch: MonkeyPatch) -> None:
    """The standing-state read failed; the snapshot read then shows a rejection. That
    rejection must hold, not be discarded because the first read came back empty."""
    module = load_review_controller()
    writes = _green_review_stage(module, monkeypatch, None)
    rejection = {"approved": False, "status": "changes_requested", "review_id": 500,
                 "submitted_at": REJECTED_AT}
    history = module._serial.factory_review_history
    monkeypatch.setattr(history, "review_state_snapshot", lambda *_a: (True, rejection))
    monkeypatch.setattr(module, "head_has_authorized_approval", lambda **_k: True)
    monkeypatch.setattr(
        module, "review_eligibility",
        lambda *_a, **_k: ReviewEligibility(
            eligible=True, status="eligible", author_models=(), qualifying=(), self_reviews=(),
            cleared_agents=(), reason="", author_unresolved=False),
    )
    monkeypatch.setattr(
        module.factory_formal_post, "ensure", lambda *_a: pytest.fail("rejection stands")
    )

    assert module.reconcile_ci_pr(PR_NUMBER)["status"] == "skipped"
    assert writes == []
