"""Semantic approvals, worker trust and cross-model review."""
from __future__ import annotations

import re
from pytest import MonkeyPatch
from tests.workflow_files import adopter_view
from tests.shell_split_support import script_text
import pytest

from tests.review_gate_support import (
    MOVED_HEAD,
    REVIEWED_HEAD,
    SCRIPTS,
    WORKFLOWS,
    _cross_model_comments,
    _review_policy,
    agent_model_author_marker,
    agent_model_review_marker,
    approval_can_promote,
    controller_comment_bodies,
    current_head_approvers,
    cursor_agent_ids_from_text,
    head_has_authorized_approval,
    head_has_cross_model_review,
    load_review_controller,
    normalize_model_family,
    pr_payload,
    producer_contribution,
    review_marker,
    shell_function_body,
    wire_controller,
)

pytestmark = pytest.mark.usefixtures("passthrough_line_review")


def test_worker_stages_the_controller_once_from_the_pre_checkout_tree() -> None:
    """The provenance writer never comes out of the branch it is recording.

    ``record_head_contribution`` runs after ``checkout_target`` has switched the
    working tree onto the pull request, so a staging helper that re-copies on
    every call would let that PR supply the controller -- and the policy module
    that parses contributor markers -- which records its own provenance. Every
    worker's staging helper must therefore be idempotent, and the first call must
    still land before any branch checkout.
    """
    for script in (
        "free-model-factory-worker-primitives.sh",
        "free-model-factory-worker.sh",
        "nvidia-factory-worker.sh",
        "omniroute-factory-worker.sh",
    ):
        source = script_text(SCRIPTS / script)
        body = shell_function_body(source, "stage_trusted_review_controller")
        guard = '[[ -z "${TRUSTED_REVIEW_CONTROLLER:-}" ]]'
        copy = 'cp .github/scripts/factory-review-controller.py'
        assert guard in body, script
        # The guard has to be tested before the copy runs, whether it is spelled
        # as an early return or as the condition of a wrapping if block.
        assert body.index(guard) < body.index(copy), script

        # A helper definition may contain its own checkout_target call that only
        # executes when that helper is invoked after staging. Ignore helper
        # bodies so this ordering check measures the worker's startup path.
        startup = source
        if "\nredirect_issue_to_overlapping_pr() {" in startup:
            startup = startup.replace(
                shell_function_body(source, "redirect_issue_to_overlapping_pr"), ""
            )
        first_call = startup.index("\nstage_trusted_review_controller\n")
        checkout = re.search(r"^\s*checkout_target \S", startup, re.MULTILINE)
        assert checkout is not None, script
        assert first_call < checkout.start(), script


def test_native_approve_body_is_not_a_semantic_approver() -> None:
    """A native GitHub APPROVE body never becomes a controller approver."""
    head = REVIEWED_HEAD
    semantic = review_marker(
        pr=123,
        head=head,
        reviewer="17",
        producer="43",
        verdict="approve",
    )
    assert current_head_approvers([semantic], pr=123, head=head) == {"17"}

    raw_approve = "LGTM\n\nAPPROVED by github-actions[bot] as OWNER"
    assert current_head_approvers([raw_approve], pr=123, head=head) == set()
    assert current_head_approvers(
        [raw_approve, "<!-- not-a-factory-marker APPROVED -->"],
        pr=123,
        head=head,
    ) == set()


def test_empty_semantic_approvers_never_authorize_even_with_native_approve_story() -> None:
    """Controller authorization ignores native APPROVE from any login or App association."""
    # Native APPROVE is outside this API; without semantic approvers the head fails closed.
    assert not head_has_authorized_approval(approvers=set(), contributors={"43"})
    assert not head_has_authorized_approval(
        approvers=set(),
        contributors={"48"},
        provenance_complete=True,
    )
    assert not approval_can_promote(
        reviewer="17",
        reviewed_head=REVIEWED_HEAD,
        current_head=MOVED_HEAD,
        verdict="approve",
        mechanical_gates_passed=True,
        contributors={"43"},
        provenance_complete=True,
    )
    # Wrong verdict (as if someone confused native APPROVED with semantic approve).
    assert not approval_can_promote(
        reviewer="17",
        reviewed_head=REVIEWED_HEAD,
        current_head=REVIEWED_HEAD,
        verdict="APPROVED",
        mechanical_gates_passed=True,
        contributors={"43"},
        provenance_complete=True,
    )


def test_authorize_ready_rejects_ready_pr_without_semantic_approve_markers(
    monkeypatch: MonkeyPatch,
) -> None:
    """authorize_ready stays false when only a native APPROVE could exist outside comments."""
    module = load_review_controller()
    writes: list[tuple[object, ...]] = []

    monkeypatch.setattr(
        module,
        "pr_json",
        lambda _pr: {
            "state": "OPEN",
            "headRefOid": REVIEWED_HEAD,
            "headRefName": "factory/43-1386-opencode-free",
            "body": "Closes #1386.\nWorker: opencode-free-model-factory-43",
            "labels": [
                {"name": "factory"},
                {"name": "factory:43"},
                {"name": "factory:ready"},
            ],
        },
    )
    monkeypatch.setattr(module, "review_comment_bodies", lambda _pr: [])
    monkeypatch.setattr(module, "model_comment_bodies", lambda _pr: [])
    monkeypatch.setattr(module, "linked_issue_from_branch", lambda _branch: None)
    monkeypatch.setattr(
        module,
        "replace_factory_labels",
        lambda *args: writes.append(args),
    )

    result = module.authorize_ready(1390)

    assert result["authorized"] is False
    assert result["approvers"] == []
    assert result["contributors"] == ["43"]
    assert result["provenance_complete"] is False
    assert writes == [(1390, "factory:unowned", "factory:review")]


def test_current_head_review_gate_never_authorizes_from_approved(
    monkeypatch: MonkeyPatch,
) -> None:
    """Native APPROVED submissions never make the mechanical review gate a pass-for-approval."""
    module = load_review_controller()
    head = REVIEWED_HEAD
    calls: list[list[str]] = []

    def fake_gh_json(args: list[str], **_kwargs: object) -> object:
        calls.append(list(args))
        joined = " ".join(args)
        if "reviews?per_page=100" in joined:
            return [[
                {
                    "state": "APPROVED",
                    "commit_id": head,
                    "user": {"login": "MarkCordova[bot]"},
                    "author_association": "OWNER",
                },
                {
                    "state": "APPROVED",
                    "commit_id": head,
                    "user": {"login": "github-actions[bot]"},
                    "author_association": "OWNER",
                },
            ]]
        if "comments?per_page=100" in joined:
            return [[]]
        raise AssertionError(f"unexpected gh call: {args}")

    monkeypatch.setattr(module, "gh_json", fake_gh_json)

    result = module.current_head_review_gate(1390, head)
    # APPROVED alone is not a deny; it is also not merge authorization.
    assert result == {
        "decision": "pass",
        "reason": "no current-head review thread blockers",
    }
    assert any("reviews?per_page=100" in " ".join(call) for call in calls)

    source = (SCRIPTS / "factory-review-controller.py").read_text(encoding="utf-8")
    gate_src = source[
        source.index("def current_head_review_gate") : source.index("def poll_mergeable_gate")
    ]
    assert '== "APPROVED"' not in gate_src
    assert '== "CHANGES_REQUESTED"' in gate_src


def test_trusted_native_changes_requested_routes_to_repair_only() -> None:
    """Native review feedback can request repairs, not bypass merge authorization."""
    workflow = adopter_view("factory-issue-pr-state-reconciler.yml")
    assert "pull_request_review:" in workflow
    assert "types: [submitted, dismissed]" in workflow
    assert "await visibility({ github, context });" in workflow
    assert (
        '[[ "$EVENT_NAME" == \'issue_comment\' || '
        '"$EVENT_NAME" == \'pull_request_review\' || '
        '"$EVENT_NAME" == \'pull_request_review_comment\' ]] && exit 0'
    ) in workflow
    # Review votes never feed ready or merge gates. Those remain controller-only.
    controller = (SCRIPTS / "factory-review-controller.py").read_text(encoding="utf-8")
    assert "head_has_cross_model_review" in controller
    assert "def authorize_ready" in controller


def test_every_scheduled_auto_merge_route_runs_the_controller_gate_first() -> None:
    """Each scheduled factory merge route checks gates before it can merge."""
    for workflow in ("factory-ready-merge-drain.yml",):
        content = (WORKFLOWS / workflow).read_text(encoding="utf-8")
        gate_call = content.index('authorized --pr')
        merge_call = content.index('gh pr merge "$pr"')
        assert gate_call < merge_call, f"{workflow} merges before the dependency gate"
        assert '--match-head-commit' in content, f"{workflow} must merge one exact head"


def test_same_model_review_is_rejected() -> None:
    """A Cursor review from the author's own model cannot authorize merge."""
    comments = _cross_model_comments(
        author_model="grok-4.6",
        reviewer_model="grok-4.6",
    )
    assert not head_has_cross_model_review(
        comments, pr=1390, head=REVIEWED_HEAD
    )


def test_different_model_review_is_accepted() -> None:
    """A different Cursor model on the exact head satisfies the merge gate."""
    comments = _cross_model_comments(
        author_model="grok-4.6",
        reviewer_model="claude-opus-5-5",
    )
    assert head_has_cross_model_review(comments, pr=1390, head=REVIEWED_HEAD)


def test_stale_head_cross_model_review_is_rejected() -> None:
    """A cross-model review bound to a previous SHA does not follow the head."""
    comments = _cross_model_comments(head=REVIEWED_HEAD)
    assert not head_has_cross_model_review(comments, pr=1390, head=MOVED_HEAD)
    assert head_has_cross_model_review(comments, pr=1390, head=REVIEWED_HEAD)


def test_missing_cross_model_review_is_rejected() -> None:
    """Factory worker approval alone is not the Cursor cross-model review."""
    comments = producer_contribution()
    comments.append(
        review_marker(
            pr=1390,
            head=REVIEWED_HEAD,
            reviewer="17",
            producer="43",
            verdict="approve",
        )
    )
    assert not head_has_cross_model_review(
        comments, pr=1390, head=REVIEWED_HEAD
    )


def test_authorize_ready_requires_cross_model_review(
    monkeypatch: MonkeyPatch,
) -> None:
    """The merge-drain authorization command refuses same-model or missing reviews."""
    module = load_review_controller()
    monkeypatch.setattr(module, "formal_head_approval", lambda *_a: True)
    monkeypatch.setattr(module, "mechanical_merge_gate", lambda _pr, _head, **_kw: {"decision": "pass", "reason": "fixture"})
    writes: list[tuple[object, ...]] = []
    monkeypatch.setattr(
        module,
        "pr_json",
        lambda _pr: {
            "state": "OPEN",
            "headRefOid": REVIEWED_HEAD,
            "headRefName": "factory/43-1386-opencode-free",
            "body": "Closes #1386.\nWorker: opencode-free-model-factory-43",
            "labels": [
                {"name": "factory"},
                {"name": "factory:unowned"},
                {"name": "factory:ready"},
            ],
        },
    )
    monkeypatch.setattr(module, "linked_issue_from_branch", lambda _branch: None)
    monkeypatch.setattr(
        module,
        "replace_factory_labels",
        lambda *args: writes.append(args),
    )

    same_model_comments = _cross_model_comments(
        author_model="grok-4.6",
        reviewer_model="grok-4.6",
    )
    monkeypatch.setattr(module, "review_comment_bodies", lambda _pr: same_model_comments)
    monkeypatch.setattr(module, "model_comment_bodies", lambda _pr: same_model_comments)
    same_model = module.authorize_ready(1390)
    assert same_model["authorized"] is False
    assert same_model["cross_model_review"] is False

    writes.clear()
    accepted_comments = _cross_model_comments(
        author_model="grok-4.6",
        reviewer_model="claude-opus-5-5",
    )
    monkeypatch.setattr(module, "review_comment_bodies", lambda _pr: accepted_comments)
    monkeypatch.setattr(module, "model_comment_bodies", lambda _pr: accepted_comments)
    accepted = module.authorize_ready(1390)
    assert accepted["authorized"] is True
    assert accepted["cross_model_review"] is True
    assert writes == []


def test_required_checks_gate_denies_red_ci() -> None:
    """Green CI is the other half of the merge gate; red required checks deny."""
    module = load_review_controller()
    denied = module.interpret_required_checks(
        [{"state": "FAILURE"}],
        command_status=1,
        stderr="",
    )
    assert denied["decision"] == "deny"
    assert "FAILURE" in str(denied["reason"])
    passed = module.interpret_required_checks(
        [{"state": "SUCCESS"}],
        command_status=0,
        stderr="",
    )
    assert passed["decision"] == "pass"


def test_missing_author_marker_does_not_block() -> None:
    """No recorded factory author: any trusted approval may count (owner policy)."""
    comments = _cross_model_comments(include_author=False)
    verdict = _review_policy.evaluate_review_eligibility(comments, pr=1390, head=REVIEWED_HEAD)
    assert verdict.eligible and verdict.author_models == ()
    assert head_has_cross_model_review(comments, pr=1390, head=REVIEWED_HEAD)
    # The review marker's own author claim is not authorship evidence.
    assert verdict.qualifying == ("claude-opus-5-5",)


def test_every_recorded_author_is_excluded() -> None:
    """With two known authors, neither may approve; the reviewer here is one of them."""
    comments = _cross_model_comments(author_model="grok-4.6")
    comments.append(
        agent_model_author_marker(
            pr=1390,
            head=REVIEWED_HEAD,
            model="claude-opus-5-5",
            agent="43",
        )
    )
    assert not head_has_cross_model_review(comments, pr=1390, head=REVIEWED_HEAD)


def test_effort_suffixes_are_the_same_model_family() -> None:
    """Cursor effort and speed suffixes do not count as a different model."""
    assert normalize_model_family("cursor-grok-4.6-high-fast") == normalize_model_family(
        "cursor-grok-4.6-low"
    )
    comments = _cross_model_comments(
        author_model="cursor-grok-4.6-high-fast",
        reviewer_model="cursor-grok-4.6-low",
    )
    assert not head_has_cross_model_review(comments, pr=1390, head=REVIEWED_HEAD)


def test_worker_that_switched_models_may_review() -> None:
    """Identity is the executed model, not the worker id's history."""
    comments = _cross_model_comments(
        author_model="grok-4.6",
        reviewer_model="claude-opus-5-5",
        author_agent="43",
        reviewer_agent="43",
    )
    verdict = _review_policy.evaluate_review_eligibility(comments, pr=1390, head=REVIEWED_HEAD)
    assert verdict.eligible
    assert verdict.cleared_agents == ("43",)
    assert _review_policy.head_has_authorized_approval(
        approvers={"43"}, contributors={"43"}, model_cleared=verdict.cleared_agents
    )


def test_owner_posted_model_markers_are_ignored() -> None:
    """Cursor-as-OWNER comments cannot spoof author or reviewer model markers."""
    author = agent_model_author_marker(
        pr=1390,
        head=REVIEWED_HEAD,
        model="grok-4.6",
        agent="43",
    )
    review = agent_model_review_marker(
        pr=1390,
        head=REVIEWED_HEAD,
        author_model="grok-4.6",
        reviewer_model="claude-opus-5-5",
        author_agent="43",
        reviewer_agent="17",
    )
    owner_comments = [
        {"user": {"login": "acme"}, "author_association": "OWNER", "body": author},
        {"user": {"login": "acme"}, "author_association": "OWNER", "body": review},
    ]
    assert controller_comment_bodies(owner_comments) == []
    assert not head_has_cross_model_review(
        controller_comment_bodies(owner_comments),
        pr=1390,
        head=REVIEWED_HEAD,
    )
    bot_comments = [
        {
            "user": {"login": "github-actions[bot]"},
            "author_association": "NONE",
            "body": author,
        },
        {
            "user": {"login": "github-actions[bot]"},
            "author_association": "NONE",
            "body": review,
        },
    ]
    bodies = controller_comment_bodies(bot_comments)
    assert head_has_cross_model_review(bodies, pr=1390, head=REVIEWED_HEAD)


def test_cursor_footer_agent_ids_are_distinct_identities() -> None:
    """PR-footer Cursor run ids are parsed as distinct agent identities."""
    body = (
        "Implemented the merge gate.\n\n"
        "https://cursor.com/agents/bc-c52d4041\n"
    )
    assert cursor_agent_ids_from_text(body) == {"bc-c52d4041"}
    assert cursor_agent_ids_from_text("no agent") == set()


def test_controller_writes_review_model_marker_on_approve(
    monkeypatch: MonkeyPatch,
) -> None:
    """An approval records which model the trusted runtime executed for it."""
    module = load_review_controller()
    payload = pr_payload(worker="17", branch_worker="43")
    comments = producer_contribution()
    _transitions, _posted, commands = wire_controller(
        monkeypatch,
        module,
        [payload, payload],
        comments=comments,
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
    expected = _review_policy.reviewer_model_marker(
        pr=1390, head=REVIEWED_HEAD, reviewer_model="roster-model-17", reviewer_agent="17"
    )
    assert ["issue", "comment", "1390", "--repo", module.REPO, "--body", expected] in commands
