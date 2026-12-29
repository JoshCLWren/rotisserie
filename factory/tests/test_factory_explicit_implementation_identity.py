"""Regression for an enrolled interactive PR whose explicit linkage is non-closing."""
from __future__ import annotations

import pytest

from tests.test_factory_work_policy import human_pr_fixture, issue_fixture, policy


@pytest.mark.parametrize("stage", ["factory:building", "factory:changes-requested", "factory:review"])
def test_enrolled_implementation_suppresses_new_intake(stage: str) -> None:
    """The pre-existing work owns the issue even while conflicted or claimed."""
    issue = issue_fixture(5954)
    other = issue_fixture(5955)
    existing = human_pr_fixture(
        number=6080,
        branch="feat/5954-v2-bugreports",
        title="Add canonical v2 bugReports Create (#5954)",
        body="Implements #5954: adds the canonical Create endpoint.",
    )
    existing["labels"] = [{"name": label} for label in ("factory", stage, "factory:46")]
    existing["mergeable"] = "CONFLICTING"
    assert policy.linked_issue_from_pr(existing) == 5954
    assert policy.issue_explicitly_closed_by_pr(existing) is None

    # Two independent scheduling snapshots/retries must both suppress intake.
    for _ in range(2):
        candidates = policy.build_candidates([issue, other], [existing])
        assigned = policy.plan_distinct_assignments(candidates, ["47", "48"])
        assert all(c.kind != "issue" or c.number != 5954 for c in assigned.values())
        assert any(c.kind == "issue" and c.number == 5955 for c in assigned.values())
    assert existing["labels"] == [
        {"name": "factory"}, {"name": stage}, {"name": "factory:46"}
    ]


@pytest.mark.parametrize(
    "body",
    [
        "Discusses #5954 and implements #5954: some details.",
        "```markdown\nImplements #5954: example only.\n```",
        "Part of #5954. This PR does not close #5954.",
        "Implements #5954x: invalid issue reference.",
    ],
)
def test_casual_or_partial_reference_is_not_implementation_identity(body: str) -> None:
    pr = human_pr_fixture(number=6080, body=body)
    pr["labels"] = [{"name": "factory"}]
    assert policy.linked_issue_from_pr(pr) is None


def test_unenrolled_and_closed_prs_do_not_suppress_implementation_intake() -> None:
    pr = human_pr_fixture(number=6080, body="Implements #5954: details.")
    assert policy.linked_issue_from_pr(pr) is None
    pr["labels"] = [{"name": "factory"}]
    pr["state"] = "CLOSED"
    assert not policy.pr_suppresses_issue_candidate(pr, {})
