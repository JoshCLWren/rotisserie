"""End-to-end reference policy through the reviewer, escalation, and closure entry points."""

import pytest

from factory_acceptance_criteria import requirements
from factory_acceptance_escalation import findings
from factory_issue_acceptance import linked_issue_mode
from factory_post_merge_closure_policy import linked_issue


@pytest.mark.parametrize("keyword", ["Closes", "Fixes", "Resolves"])
@pytest.mark.parametrize("separator, end", [(" ", ""), (": ", "."), (":", ";")])
def test_closing_references_agree(keyword: str, separator: str, end: str) -> None:
    body = f"{keyword}{separator}#123{end}"
    assert linked_issue_mode("topic", body) == (123, False)
    assert linked_issue("topic", body) == 123


@pytest.mark.parametrize("declaration", [
    "Part of #123", "Part of #123.", "PART OF: #123;", "Part of #123 and governed by #8.\r\n",
])
def test_partial_references_review_but_never_close(declaration: str) -> None:
    assert linked_issue_mode("factory/4-123-topic", declaration) == (123, True)
    assert linked_issue_mode("topic", declaration) == (123, True)
    assert linked_issue("factory/4-123-topic", declaration) is None
    assert linked_issue("topic", declaration) is None


@pytest.mark.parametrize("metadata", ["Related: #123", "Related to #123.", "Related #123"])
def test_related_is_context_not_work_or_permission_to_close(metadata: str) -> None:
    assert linked_issue_mode("topic", metadata) == (None, False)
    assert linked_issue("topic", metadata) is None
    assert linked_issue("factory/4-123-topic", metadata) is None
    assert linked_issue_mode("factory/4-123-topic", metadata) == (123, False)


def test_escalation_and_review_number_real_criteria_not_metadata() -> None:
    body = "## Scope\nPart of #12\nRelated: #13.\nCloses #14\n- Preserve the issue history."
    assert requirements(body) == ["Scope: Preserve the issue history."]
    assert "A1 (Scope: Preserve the issue history.)" in findings(["A1: missing evidence"], body)


def test_negation_foreign_references_and_conflicting_scopes_stay_safe() -> None:
    assert linked_issue_mode("topic", "Does not close: #12.") == (None, False)
    assert linked_issue("factory/8-12-x", "Does not close: #12.") is None
    assert linked_issue_mode("topic", "Closes org/other#12") == (None, False)
    assert linked_issue("topic", "Closes org/other#12") is None
    assert linked_issue("topic", "Closes #12x.") is None
    body = "Closes #12.\nPart of #12"
    assert linked_issue_mode("topic", body) == (12, False)
    assert linked_issue("topic", body) is None
