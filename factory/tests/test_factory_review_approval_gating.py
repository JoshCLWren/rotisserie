"""Approval markers are emitted only after every exact-head gate passes."""

from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest

from tests.test_factory_review_gate import (
    REVIEWED_HEAD,
    contributor_comment,
    load_review_controller,
    pr_payload,
    producer_contribution,
    review_gate_fixture,
    wire_controller,
)

pytestmark = pytest.mark.usefixtures("passthrough_line_review")


def assert_no_approval(posted: list[dict[str, object]]) -> None:
    assert all(item.get("marker") is None for item in posted)
    assert all(item.get("acceptance_marker") is None for item in posted)
    assert all(item.get("verdict") != "approve" for item in posted)


def test_self_review_never_posts_an_approval_comment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = load_review_controller()
    payload = pr_payload(worker="43", branch_worker="43")
    transitions, posted, _commands = wire_controller(
        monkeypatch, module, [payload], include_diff_inspection=True
    )

    result = module.handle_review(
        worker="43",
        pr_number=1390,
        verdict="approve",
        reviewed_head=REVIEWED_HEAD,
        review_log="/tmp/model.log",
    )

    assert result["status"] == "self-review-blocked"
    assert transitions[-1]["pr_stage"] == "factory:review"
    assert posted
    assert_no_approval(posted)


def test_ineligible_review_never_posts_an_approval_comment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = load_review_controller()
    payload = pr_payload(worker="17", branch_worker="43")
    transitions, posted, _commands = wire_controller(
        monkeypatch,
        module,
        [payload],
        comments=producer_contribution(),
        mechanical=True,
    )
    monkeypatch.setattr(
        module,
        "review_eligibility",
        lambda *_a, **_kw: review_gate_fixture("reviewer-model-unrecorded"),
    )

    result = module.handle_review(
        worker="17",
        pr_number=1390,
        verdict="approve",
        reviewed_head=REVIEWED_HEAD,
        review_log="/tmp/model.log",
    )

    assert result["status"] == "reviewer-model-unrecorded"
    assert transitions[-1]["pr_stage"] == "factory:review"
    assert_no_approval(posted)


def test_mechanical_failure_posts_repair_not_approval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = load_review_controller()
    payload = pr_payload(worker="17", branch_worker="43")
    transitions, posted, _commands = wire_controller(
        monkeypatch,
        module,
        [payload, payload],
        mechanical=False,
        include_diff_inspection=True,
    )

    result = module.handle_review(
        worker="17",
        pr_number=1390,
        verdict="approve",
        reviewed_head=REVIEWED_HEAD,
        review_log="/tmp/model.log",
    )

    assert result["status"] == "approved-mechanical-failure"
    assert transitions[-1]["pr_stage"] == "factory:changes-requested"
    assert_no_approval(posted)
    assert any(item.get("verdict") == "repair" for item in posted)


def test_deferred_retry_posts_one_approval_with_acceptance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = load_review_controller()
    payload = pr_payload(worker="17", branch_worker="43")
    transitions, posted, _commands = wire_controller(
        monkeypatch,
        module,
        [payload, payload],
        mechanical="retry",
        include_diff_inspection=True,
    )

    result = module.handle_review(
        worker="17",
        pr_number=1390,
        verdict="approve",
        reviewed_head=REVIEWED_HEAD,
        review_log="/tmp/model.log",
    )

    assert result["status"] == "approved-deferred"
    assert transitions[-1]["pr_stage"] == "factory:ci"
    assert len(posted) == 1
    assert posted[0]["marker"] is not None
    assert posted[0]["acceptance_marker"] is not None
    assert posted[0]["verdict"] == "approve"


def test_provenance_failure_never_posts_an_approval_comment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = load_review_controller()
    payload = pr_payload(worker="17", branch_worker="43")
    transitions, posted, _commands = wire_controller(
        monkeypatch,
        module,
        [payload],
        comments=producer_contribution(),
    )
    monkeypatch.setattr(module, "attest_exact_head_author", lambda **_kwargs: None)

    def fail(**_kwargs: object) -> None:
        raise RuntimeError("controller provenance write failed")

    monkeypatch.setattr(module, "persist_cross_model_review_marker", fail)

    result = module.handle_review(
        worker="17",
        pr_number=1390,
        verdict="approve",
        reviewed_head=REVIEWED_HEAD,
        review_log="/tmp/model.log",
    )

    assert result["status"] == "provenance-infrastructure-blocked"
    assert transitions[-1]["pr_stage"] == "factory:blocked"
    assert_no_approval(posted)


def test_contributor_reread_failure_never_posts_an_approval_comment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = load_review_controller()
    payload = pr_payload(worker="17", branch_worker="43")
    transitions, posted, _commands = wire_controller(
        monkeypatch,
        module,
        [payload, payload],
        include_diff_inspection=True,
    )
    reads: list[list[str]] = [
        [],
        [contributor_comment(pr=1390, head=REVIEWED_HEAD, worker="17", epoch=2)],
    ]
    monkeypatch.setattr(
        module,
        "review_comment_bodies",
        lambda _pr: list(reads.pop(0)) if reads else [],
    )

    result = module.handle_review(
        worker="17",
        pr_number=1390,
        verdict="approve",
        reviewed_head=REVIEWED_HEAD,
        review_log="/tmp/model.log",
    )

    assert result["status"] == "approved-not-ready"
    assert transitions[-1]["pr_stage"] == "factory:review"
    assert_no_approval(posted)


def test_authorized_ready_posts_one_approval_with_acceptance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = load_review_controller()
    payload = pr_payload(worker="17", branch_worker="43")
    transitions, posted, _commands = wire_controller(
        monkeypatch,
        module,
        [payload, payload],
        comments=producer_contribution(),
        mechanical=True,
        include_diff_inspection=True,
    )

    result = module.handle_review(
        worker="17",
        pr_number=1390,
        verdict="approve",
        reviewed_head=REVIEWED_HEAD,
        review_log="/tmp/model.log",
    )

    assert result["status"] == "ready"
    assert transitions[-1]["pr_stage"] == "factory:ready"
    markers = [item for item in posted if item.get("marker") is not None]
    assert len(markers) == 1
    assert markers[0]["acceptance_marker"] is not None
    assert markers[0]["marker"] == module.review_marker(
        pr=1390, head=REVIEWED_HEAD, reviewer="17", producer="43", verdict="approve"
    )


def test_real_mechanical_gate_sees_acceptance_attestation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = load_review_controller()
    payload = pr_payload(worker="17", branch_worker="43")
    issue_body = "## Acceptance\n- Implement target behavior\n"
    store: list[str] = []
    transitions: list[dict[str, object]] = []
    passing = {"decision": "pass", "reason": "ok"}

    class Result:
        returncode = 0
        stdout = "app/feature.py\n"
        stderr = ""

    def fake_run_gh(args: list[str], **_kwargs: object) -> Result:
        if args[:2] == ["issue", "comment"]:
            store.append(args[args.index("--body") + 1])
        return Result()

    author = module.agent_model_author_marker(
        pr=1390, head=REVIEWED_HEAD, model="gpt-6", agent="interactive-acme"
    )
    contributor = contributor_comment(pr=1390, head=REVIEWED_HEAD, worker="43", epoch=1)
    monkeypatch.setattr(module, "pr_json", lambda _pr: payload)
    monkeypatch.setattr(module, "target_owned_by_worker", lambda *_a: True)
    monkeypatch.setattr(module, "target_json", lambda _n: {"state": "open", "body": issue_body})
    monkeypatch.setattr(module, "implementation_delivery_gate", lambda *_a: passing)
    monkeypatch.setattr(module.issue_acceptance, "validate", lambda *_a, **_k: [])
    monkeypatch.setattr(
        module, "review_excerpt", lambda *_a, **_k: "git diff HEAD~1\nsemantic findings"
    )
    monkeypatch.setattr(module, "review_comment_bodies", lambda _pr: [contributor])
    monkeypatch.setattr(module, "model_comment_bodies", lambda _pr: [author, *store])
    monkeypatch.setattr(module, "review_eligibility", lambda *_a, **_kw: review_gate_fixture())
    monkeypatch.setattr(module, "attest_exact_head_author", lambda **_k: None)
    monkeypatch.setattr(module, "persist_cross_model_review_marker", lambda **_k: None)
    monkeypatch.setattr(module, "poll_mergeable_gate", lambda *_a: passing)
    monkeypatch.setattr(module, "required_checks_gate", lambda *_a: passing)
    monkeypatch.setattr(module, "current_head_review_gate", lambda *_a: passing)
    monkeypatch.setattr(module, "declared_dependency_gate", lambda *_a: passing)
    monkeypatch.setitem(
        sys.modules,
        "factory_migration_versions",
        SimpleNamespace(merge_gate=lambda *_a: passing),
    )
    monkeypatch.setattr(module, "run_gh", fake_run_gh)
    monkeypatch.setattr(
        module, "transition_pr_and_linked_issue", lambda **kw: transitions.append(kw)
    )
    monkeypatch.setattr(module, "set_review_approval_visibility", lambda *_a: None)
    monkeypatch.setattr(module, "formal_head_approval", lambda *_a: True)

    result = module.handle_review(
        worker="17",
        pr_number=1390,
        verdict="approve",
        reviewed_head=REVIEWED_HEAD,
        review_log="/tmp/model.log",
    )

    assert result["status"] == "ready"
    assert transitions[-1]["pr_stage"] == "factory:ready"
    acceptance = module.issue_acceptance.marker(1386, REVIEWED_HEAD, issue_body)
    assert store.index(acceptance) == 0
    assert any(line.startswith("<!-- widgets-factory-semantic-review-v1:") for line in store)


def test_deferred_retry_rechecks_contributor_before_approval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = load_review_controller()
    payload = pr_payload(worker="17", branch_worker="43")
    transitions, posted, _commands = wire_controller(
        monkeypatch,
        module,
        [payload, payload],
        mechanical="retry",
        include_diff_inspection=True,
    )
    reads: list[list[str]] = [
        [],
        [contributor_comment(pr=1390, head=REVIEWED_HEAD, worker="17", epoch=2)],
    ]
    monkeypatch.setattr(
        module,
        "review_comment_bodies",
        lambda _pr: list(reads.pop(0)) if reads else [],
    )

    result = module.handle_review(
        worker="17",
        pr_number=1390,
        verdict="approve",
        reviewed_head=REVIEWED_HEAD,
        review_log="/tmp/model.log",
    )

    assert result["status"] == "approved-not-ready"
    assert transitions[-1]["pr_stage"] == "factory:review"
    assert_no_approval(posted)


def test_deferred_retry_refuses_moved_head_without_approval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = load_review_controller()
    payload = pr_payload(worker="17", branch_worker="43")
    moved = pr_payload(worker="17", head="b" * 40, branch_worker="43")
    transitions, posted, _commands = wire_controller(
        monkeypatch,
        module,
        [payload, moved],
        mechanical="retry",
        include_diff_inspection=True,
    )

    result = module.handle_review(
        worker="17",
        pr_number=1390,
        verdict="approve",
        reviewed_head=REVIEWED_HEAD,
        review_log="/tmp/model.log",
    )

    assert result["status"] == "approved-not-ready"
    assert result["head"] == "b" * 40
    assert transitions[-1]["pr_stage"] == "factory:review"
    assert_no_approval(posted)
