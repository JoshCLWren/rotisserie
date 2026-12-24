"""The assigned task follows the owner's adopted outside-worker prompt."""

from __future__ import annotations

import re

from rotisserie.factory_console.service import assign_task

# Brief wording is not the contract; the instructions are. Assert meaning
# markers so a rename or rephrase does not break these tests. Exact text
# stays only where a machine parses it: verdict lines, model lines, labels,
# and reference formats.
CONCEPTS = {
    "names_reviewed_sha": r"(names?|records?|states?)[^.]{0,50}\b(SHA|head commit)\b",
    "source_only": r"\b(source-only|read-only)\b[^.]{0,30}\breview\b",
    "trusted_green_ci": (
        r"(controller|coordinator)[^.]{0,60}\b(verified|confirmed)\b"
        r"[^.]{0,60}\bCI\b[^.]{0,30}\bpass"
    ),
    "no_run_tests_or_ci": (r"do not[^.]{0,80}\b(run|rerun)\b[^.]{0,40}\b(tests?|CI|builds?)\b"),
    "no_poll_checks": r"do not[^.]{0,60}\b(query|poll)\b[^.]{0,40}\bcheck",
    "approval_belongs_to_pr": r"approval belongs to the (pull request|PR)\b",
    "no_head_recheck": (
        r"do not[^.]{0,40}\b(recheck|check)\b[^.]{0,40}\bhead\b"
        r"[^.]{0,30}\b(moved|changed)\b"
    ),
    "ci_pending_duty": r"if CI is (pending|running|queued)",
    "same_model_not_independent": (
        r"same model[^.]{0,60}\bnot independent\b"
        r"|not independent[^.]{0,60}\bsame model\b"
    ),
    "push_nothing": r"\bpush nothing\b|\bdo not push\b|\bnever push\b",
    "edit_no_code": r"\bedit no code\b|\bdo not edit\b|\bno code edits?\b",
    "push_to_branch": r"\bpush\b[^.]{0,40}\bbranch\b",
}


def assert_concept(text: str, name: str) -> None:
    assert re.search(CONCEPTS[name], text, re.IGNORECASE), f"missing brief concept: {name}"


def assert_no_concept(text: str, name: str) -> None:
    assert not re.search(CONCEPTS[name], text, re.IGNORECASE), (
        f"brief must not carry concept: {name}"
    )


def test_review_task_matches_the_verdict_and_independence_rules() -> None:
    text = " ".join(assign_task.STEPS["review"])
    # Exact: verdict lines are machine-parsed markers.
    assert "`Verdict: approve`" in text
    assert "`Verdict: changes-requested` or `Verdict: approve`" in text
    assert_concept(text, "names_reviewed_sha")
    assert_concept(text, "source_only")
    assert_concept(text, "trusted_green_ci")
    assert_concept(text, "no_run_tests_or_ci")
    assert_concept(text, "no_poll_checks")
    assert_concept(text, "approval_belongs_to_pr")
    # Reviewer duties the owner removed: no head recheck, no CI waiting.
    assert_concept(text, "no_head_recheck")
    assert_no_concept(text, "ci_pending_duty")
    assert_concept(text, "same_model_not_independent")
    assert "`factory:parked`" in text  # exact: label name
    assert "**Comment**" in text


def test_incident_implementation_refers_instead_of_closing() -> None:
    assert "`Refs {ref}`" in " ".join(assign_task.STEPS["implement"])


def test_every_model_line_step_explains_an_unexposed_model() -> None:
    for kind in ("implement", "review", "review-findings", "ci-repair"):
        assert "`Model: <tool name> (model unavailable)`" in " ".join(assign_task.STEPS[kind]), kind


def test_review_assignment_footer_is_source_only() -> None:
    review = assign_task.comment("pr:7", "claude", "task", "<!-- m -->", kind="review")
    repair = assign_task.comment("pr:7", "claude", "task", "<!-- m -->", kind="ci-repair")
    assert_concept(review, "push_nothing")
    assert_concept(review, "edit_no_code")
    assert_no_concept(review, "push_to_branch")
    assert_concept(repair, "push_to_branch")
