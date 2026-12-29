"""Evidence-only verification cannot turn a no-op into implementation credit."""

import hashlib
from dataclasses import replace

import factory_implementation_delivery as delivery
import pytest
from factory_verification_evidence import (
    Observation,
    PriorDelivery,
    VerificationContext,
    decide,
    is_verification_only,
    verification_criteria,
)

BODY = (
    "<!-- example-factory-split-child-v1:parent-5718:index-3 -->\n\n"
    "Part of #5718.\n\nWork type: acceptance-only\n\n"
    "## Acceptance criteria\n"
    "- No frontend caller or test mock references the legacy paths.\n"
    "- The service posts to the canonical endpoint, covered by a focused unit test.\n"
)
HEAD = "a" * 40


@pytest.fixture
def context():
    return VerificationContext(
        repo="example/repo", issue=5955, body=BODY, revision=HEAD,
        labels=("factory",), claim_id="verification-claim", action="verify",
        worker="producer", claim_current=True, prerequisites_complete=True,
        closure_authorized=True,
    )


def observations(context):
    return [
        Observation(
            repo=context.repo, issue=context.issue,
            issue_digest=hashlib.sha256(context.body.encode()).hexdigest(),
            revision=context.revision, claim_id=context.claim_id,
            criterion=f"A{index}", verifier="independent-reviewer", environment="ci",
            result="pass", check_ref=f"check-run/{index}",
            evidence=f"Observed focused check for {criterion.text}",
        )
        for index, criterion in enumerate(verification_criteria(context.body), 1)
    ]


def test_previously_delivered_split_child_requires_no_new_diff(context):
    previous = PriorDelivery(context.repo, 5939, "b" * 40, HEAD, True, True, "d" * 40)
    assert is_verification_only(context.body)
    assert delivery.is_implementation_issue(context.body)
    assert decide(context, observations(context), prior_delivery=previous).status == "verified"
    assert decide(context, [], prior_delivery=previous).status == "unverified"
    assert decide(context, observations(context), prior_delivery=replace(
        previous, ancestor=False,
    )).status == "unverified"


@pytest.mark.parametrize("body", [
    "Fix a bug. Verification-only prose is not an authorization.",
    "Work type: implementation\nWork type: acceptance-only",
    "Issue type: docs-only",
    "Work type: test-only",
])
def test_ordinary_implementation_cannot_take_the_evidence_path(context, body):
    assert not is_verification_only(body)
    ordinary = replace(context, body=body)
    assert decide(ordinary, []).status == "unverified"


@pytest.mark.parametrize("change", [
    {"action": "implement"}, {"claim_current": False}, {"closure_authorized": False},
    {"prerequisites_complete": False}, {"labels": ("factory", "epic")},
    {"body": BODY + "\n<!-- factory-execution:manual-only -->"},
])
def test_existing_authorization_and_dependency_gates_hold(context, change):
    blocked = replace(context, **change)
    assert decide(blocked, observations(blocked)).status == "unverified"


@pytest.mark.parametrize("change", [
    {"revision": "b" * 40}, {"issue": 123}, {"issue_digest": "c" * 64},
    {"claim_id": "other-claim"}, {"verifier": "producer"}, {"check_ref": ""},
    {"repo": "other/repo"},
])
def test_stale_foreign_self_review_or_missing_checks_do_not_complete(context, change):
    found = observations(context)
    found[0] = replace(found[0], **change)
    assert decide(context, found).status == "unverified"


def test_failing_regression_and_inaccessible_qa_are_not_success(context):
    found = observations(context)
    assert decide(context, found[:-1]).status == "unverified"
    assert decide(context, [*found, found[0]]).status == "unverified"
    assert decide(context, [replace(found[0], result="fail"), *found[1:]]).status == (
        "implementation-required"
    )
    assert decide(context, [replace(found[0], result="unavailable"), *found[1:]]).status == (
        "capability-blocked"
    )


def test_deployed_criterion_needs_deployed_evidence(context):
    live = replace(context, body=BODY + "- Verify the canonical route in production.\n")
    found = observations(live)
    assert decide(live, found).status == "unverified"
    found[-1] = replace(found[-1], environment="deployed")
    assert decide(live, found).status == "verified"


def test_existing_implementation_delivery_gate_is_unchanged():
    assert delivery.pr_delivers_implementation("Fix behavior", [], None)[0] is False
