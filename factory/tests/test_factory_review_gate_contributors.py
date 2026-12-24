"""Exact-head contributor provenance and repairer independence."""
from __future__ import annotations

from pathlib import Path
import pytest
from pytest import MonkeyPatch

from tests.review_gate_support import (
    FACTORY_GIT_IDENTITY,
    REVIEWED_HEAD,
    approval_can_promote,
    contributor_comment,
    current_head_contributors,
    head_contributor_marker,
    head_contributor_provenance,
    head_has_authorized_approval,
    load_review_controller,
    parse_head_contributor_marker,
    pr_payload,
    recorded_pr_contributors,
    shared_factory_git_identity,
    wire_controller,
)

pytestmark = pytest.mark.usefixtures("passthrough_line_review")

def test_parse_head_contributor_marker() -> None:
    """Parse the new head contributor marker format."""
    line = (
        "<!-- widgets-factory-head-contributor-v1:"
        "pr-123:head-abcdef1234567890abcdef1234567890abcdef12:worker-42:epoch-1234567890 -->"
    )
    result = parse_head_contributor_marker(line)
    assert result is not None
    assert result["pr"] == "123"
    assert result["head"] == "abcdef1234567890abcdef1234567890abcdef12"
    assert result["worker"] == "42"
    assert result["epoch"] == "1234567890"


def test_head_contributor_marker_roundtrip() -> None:
    """Marker generation and parsing are inverses."""
    marker = head_contributor_marker(
        pr=123,
        head="abcdef1234567890abcdef1234567890abcdef12",
        worker="42",
        epoch=1234567890,
    )
    parsed = parse_head_contributor_marker(marker)
    assert parsed is not None
    assert parsed["pr"] == "123"
    assert parsed["head"] == "abcdef1234567890abcdef1234567890abcdef12"
    assert parsed["worker"] == "42"
    assert parsed["epoch"] == "1234567890"


def test_current_head_contributors_filters_by_pr_and_head() -> None:
    """Contributor extraction respects PR number and head SHA."""
    head_aaa = "a" * 40
    head_bbb = "b" * 40
    comments = [
        contributor_comment(head=head_aaa, worker="1", epoch=1),
        contributor_comment(head=head_aaa, worker="2", epoch=2),
        contributor_comment(head=head_bbb, worker="1", epoch=3),
        contributor_comment(pr=456, head=head_aaa, worker="3", epoch=4),
    ]
    contributors = current_head_contributors(comments, pr=123, head=head_aaa)
    assert contributors == {"1", "2"}


def test_current_head_contributors_rejects_embedded_markers() -> None:
    """A marker pasted into worker prose never reads as controller provenance."""
    head = "a" * 40
    marker = head_contributor_marker(pr=123, head=head, worker="59", epoch=2)
    worker_authored = [
        f"{marker}\n\n### Factory resume packet\nHead: `{head}`",
        f"factory: advance PR #123\n{marker}",
        f"{marker} <!-- claimed by worker 59 -->",
        "",
    ]
    assert current_head_contributors(worker_authored, pr=123, head=head) == set()


def test_head_contributor_provenance_includes_declared_producer() -> None:
    """The branch/body producer authored every head of its own branch."""
    head = "a" * 40
    contributors, provenance_complete = head_contributor_provenance(
        [contributor_comment(head=head, worker="59", epoch=2)],
        pr=123,
        head=head,
        producer="29",
    )
    assert contributors == {"29", "59"}
    assert provenance_complete is True

    without_markers, complete = head_contributor_provenance([], pr=123, head=head, producer="29")
    assert without_markers == {"29"}
    assert complete is False


def test_head_has_authorized_approval_with_contributors() -> None:
    """Reviewer eligibility is determined by the contributor set, not only the producer."""
    # A reviewer outside the contributor set authorizes a head with provenance.
    assert head_has_authorized_approval(
        approvers={"17"},
        contributors={"42"},
        provenance_complete=True,
    )
    # The only approver is a contributor, so no eligible reviewer exists.
    assert not head_has_authorized_approval(
        approvers={"17"},
        contributors={"42", "17"},
        provenance_complete=True,
    )
    # One eligible reviewer is enough even when another contributor also approved.
    assert head_has_authorized_approval(
        approvers={"42", "17"},
        contributors={"42"},
        provenance_complete=True,
    )
    # No provenance (historical PR): one approval suffices; missing records don't block.
    assert head_has_authorized_approval(approvers={"17"})


def test_approval_can_promote_blocks_contributors() -> None:
    """A contributor cannot promote the exact head they contributed to."""
    head_aaa = "a" * 40
    head_bbb = "b" * 40
    # Independent reviewer can promote.
    assert approval_can_promote(
        contributors={"42"},
        provenance_complete=True,
        reviewer="17",
        reviewed_head=head_aaa,
        current_head=head_aaa,
        verdict="approve",
        mechanical_gates_passed=True,
    )
    # Contributor cannot promote.
    assert not approval_can_promote(
        contributors={"42", "17"},
        provenance_complete=True,
        reviewer="17",
        reviewed_head=head_aaa,
        current_head=head_aaa,
        verdict="approve",
        mechanical_gates_passed=True,
    )
    # Head changed -> not authorized.
    assert not approval_can_promote(
        contributors={"42"},
        provenance_complete=True,
        reviewer="17",
        reviewed_head=head_aaa,
        current_head=head_bbb,
        verdict="approve",
        mechanical_gates_passed=True,
    )
    # Mechanical gates failed -> not authorized.
    assert not approval_can_promote(
        contributors={"42"},
        provenance_complete=True,
        reviewer="17",
        reviewed_head=head_aaa,
        current_head=head_aaa,
        verdict="approve",
        mechanical_gates_passed=False,
    )
    # Verdict not approve -> not authorized.
    assert not approval_can_promote(
        contributors={"42"},
        provenance_complete=True,
        reviewer="17",
        reviewed_head=head_aaa,
        current_head=head_aaa,
        verdict="repair",
        mechanical_gates_passed=True,
    )


def test_pr2846_shape_repairer_b_cannot_approve_its_own_repair() -> None:
    """Producer A opens the PR, repairer B repairs it, B still cannot approve."""
    head_1 = "a" * 40
    head_2 = "b" * 40
    comments = [
        contributor_comment(head=head_1, worker="29", epoch=1),
        contributor_comment(head=head_2, worker="59", epoch=2),
    ]

    contributors, provenance_complete = head_contributor_provenance(
        comments, pr=123, head=head_2, producer="29"
    )
    assert contributors == {"29", "59"}
    assert provenance_complete is True

    # Repairer B cannot approve the head containing B's own repair.
    assert not approval_can_promote(
        contributors=contributors,
        provenance_complete=provenance_complete,
        reviewer="59",
        reviewed_head=head_2,
        current_head=head_2,
        verdict="approve",
        mechanical_gates_passed=True,
    )
    # Producer A cannot approve the head either.
    assert not approval_can_promote(
        contributors=contributors,
        provenance_complete=provenance_complete,
        reviewer="29",
        reviewed_head=head_2,
        current_head=head_2,
        verdict="approve",
        mechanical_gates_passed=True,
    )
    # Worker C, who authored none of this head, can approve it.
    assert approval_can_promote(
        contributors=contributors,
        provenance_complete=provenance_complete,
        reviewer="17",
        reviewed_head=head_2,
        current_head=head_2,
        verdict="approve",
        mechanical_gates_passed=True,
    )


def test_earlier_repairer_cannot_approve_a_head_that_still_carries_its_commits() -> None:
    """A superseded repairer's record still excludes it from the newer head.

    #2846's shape one repair cycle later: producer A opens, repairer B pushes,
    then repairer C pushes again. C's head is stacked on B's, so B's commits are
    still reachable from it, yet B has no marker bound to C's exact head. Binding
    exclusion to the exact head alone would let B attest its own code.
    """
    head_1 = "a" * 40
    head_2 = "b" * 40
    head_3 = "c" * 40
    comments = [
        contributor_comment(head=head_1, worker="29", epoch=1),
        contributor_comment(head=head_2, worker="59", epoch=2),
        contributor_comment(head=head_3, worker="77", epoch=3),
    ]

    # The exact-head record alone proves insufficient, which is why it must not
    # be what eligibility is derived from.
    assert current_head_contributors(comments, pr=123, head=head_3) == {"77"}
    assert recorded_pr_contributors(comments, pr=123) == {"29", "59", "77"}

    contributors, provenance_complete = head_contributor_provenance(
        comments, pr=123, head=head_3, producer="29"
    )
    assert contributors == {"29", "59", "77"}
    assert provenance_complete is True

    for worker in ("29", "59", "77"):
        assert not approval_can_promote(
            contributors=contributors,
            provenance_complete=provenance_complete,
            reviewer=worker,
            reviewed_head=head_3,
            current_head=head_3,
            verdict="approve",
            mechanical_gates_passed=True,
        ), f"worker {worker} authored commits reachable from head 3"

    assert approval_can_promote(
        contributors=contributors,
        provenance_complete=provenance_complete,
        reviewer="17",
        reviewed_head=head_3,
        current_head=head_3,
        verdict="approve",
        mechanical_gates_passed=True,
    )


def test_superseded_record_still_fails_closed_for_its_own_head() -> None:
    """A head with no record of its own is never treated as fully accounted for.

    Excluding the whole lineage widens who is disqualified, so the
    single-reviewer shortcut must still depend on a record for the exact head.
    """
    head_2 = "b" * 40
    head_3 = "c" * 40
    unrecorded_head = "d" * 40
    comments = [
        contributor_comment(head=head_2, worker="59", epoch=2),
        contributor_comment(head=head_3, worker="77", epoch=3),
    ]

    contributors, provenance_complete = head_contributor_provenance(
        comments, pr=123, head=unrecorded_head, producer="29"
    )
    assert contributors == {"29", "59", "77"}
    assert provenance_complete is False
    # Recorded lineage stays excluded; the one independent reviewer counts.
    assert not head_has_authorized_approval(
        approvers={"29", "59", "77"}, contributors=contributors
    )
    assert head_has_authorized_approval(
        approvers={"17", "29", "59", "77"}, contributors=contributors
    )
    assert head_has_authorized_approval(
        approvers={"17", "21"}, contributors=contributors, provenance_complete=provenance_complete
    )
    assert head_has_authorized_approval(
        approvers={"17"}, contributors=contributors, provenance_complete=True
    )


def test_lineage_exclusion_does_not_leak_across_pull_requests() -> None:
    """Contributor records are per pull request, never repository-wide."""
    head = "a" * 40
    comments = [
        contributor_comment(pr=123, head=head, worker="59", epoch=2),
        contributor_comment(pr=456, head=head, worker="77", epoch=3),
    ]

    assert recorded_pr_contributors(comments, pr=123) == {"59"}
    contributors, _complete = head_contributor_provenance(comments, pr=123, head=head, producer="29")
    assert contributors == {"29", "59"}
    assert approval_can_promote(
        contributors=contributors,
        provenance_complete=True,
        reviewer="77",
        reviewed_head=head,
        current_head=head,
        verdict="approve",
        mechanical_gates_passed=True,
    )


def test_controller_blocks_a_superseded_repairer_on_a_later_head(
    monkeypatch: MonkeyPatch,
) -> None:
    """The controller refuses the lineage, not just the current head's marker."""
    module = load_review_controller()
    payload = pr_payload(worker="59", branch_worker="29")
    contributions = [
        contributor_comment(pr=1390, head="b" * 40, worker="29", epoch=1),
        contributor_comment(pr=1390, head="c" * 40, worker="59", epoch=2),
        contributor_comment(pr=1390, head=REVIEWED_HEAD, worker="77", epoch=3),
    ]
    transitions, posted, _commands = wire_controller(
        monkeypatch, module, [payload], comments=contributions, include_diff_inspection=True
    )

    result = module.handle_review(
        worker="59",
        pr_number=1390,
        verdict="approve",
        reviewed_head=REVIEWED_HEAD,
        review_log="/tmp/model.log",
    )

    assert result["status"] == "self-review-blocked"
    assert all(item["pr_stage"] != "factory:ready" for item in transitions)
    assert transitions[-1]["pr_stage"] == "factory:review"
    assert not any(item.get("marker") for item in posted)


def test_shared_git_identity_cannot_attribute_two_workers(tmp_path: Path) -> None:
    """Factory pushes share one Git identity, so attribution stays marker-based."""
    head_1 = "a" * 40
    head_2 = "b" * 40
    comments = [
        contributor_comment(head=head_1, worker="29", epoch=1),
        contributor_comment(head=head_2, worker="59", epoch=2),
    ]
    # Two separate factory commits really can carry byte-identical author and
    # committer identities, so Git identity collapses workers 29 and 59 into one
    # indistinguishable author...
    git_identity = shared_factory_git_identity(tmp_path / "shared-identity")
    assert git_identity == FACTORY_GIT_IDENTITY
    # ...while trusted provenance still keeps the two workers distinct per exact
    # head, and no Git identity string can ever be read as a contributor.
    assert current_head_contributors(comments, pr=123, head=head_1) == {"29"}
    assert current_head_contributors(comments, pr=123, head=head_2) == {"59"}
    assert git_identity not in current_head_contributors(comments, pr=123, head=head_1)
    assert git_identity not in current_head_contributors(comments, pr=123, head=head_2)


def test_multiple_repairers_are_all_excluded() -> None:
    """Every worker that authored the head is excluded from reviewing it."""
    head = "c" * 40
    comments = [
        contributor_comment(head=head, worker="10", epoch=1),
        contributor_comment(head=head, worker="20", epoch=2),
        contributor_comment(head=head, worker="30", epoch=3),
    ]
    contributors, provenance_complete = head_contributor_provenance(
        comments, pr=123, head=head, producer="10"
    )
    assert contributors == {"10", "20", "30"}
    assert provenance_complete is True

    for worker in ("10", "20", "30"):
        assert not approval_can_promote(
            contributors=contributors,
            provenance_complete=provenance_complete,
            reviewer=worker,
            reviewed_head=head,
            current_head=head,
            verdict="approve",
            mechanical_gates_passed=True,
        ), f"worker {worker} must not approve a head it authored"

    assert approval_can_promote(
        contributors=contributors,
        provenance_complete=provenance_complete,
        reviewer="40",
        reviewed_head=head,
        current_head=head,
        verdict="approve",
        mechanical_gates_passed=True,
    )


def test_missing_provenance_still_excludes_the_known_producer() -> None:
    """A head with no controller provenance: the producer still cannot approve it."""
    head = "d" * 40
    contributors, provenance_complete = head_contributor_provenance(
        [], pr=123, head=head, producer="29"
    )
    assert contributors == {"29"}
    assert provenance_complete is False

    # The producer cannot approve; one other reviewer is independent.
    assert not head_has_authorized_approval(approvers={"29"}, contributors=contributors)
    assert head_has_authorized_approval(
        approvers={"29", "17"},
        contributors=contributors,
    )
    # Two reviewers other than the producer authorize the head.
    assert head_has_authorized_approval(
        approvers={"17", "21"},
        contributors=contributors,
    )
    # A head with no provenance at all: one independent approval counts.
    assert head_has_authorized_approval(approvers={"17"}, contributors=set())
    assert head_has_authorized_approval(approvers={"17", "21"}, contributors=set())
