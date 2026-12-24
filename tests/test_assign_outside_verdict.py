"""The assigned task follows the owner's adopted outside-worker prompt."""

from __future__ import annotations

from rotisserie.factory_console.service import assign_task


def test_review_task_matches_the_verdict_and_independence_rules() -> None:
    text = " ".join(assign_task.STEPS["review"])
    assert "`Verdict: approve`" in text
    assert "`Verdict: changes-requested` or `Verdict: approve`" in text
    assert "names the reviewed head commit SHA" in text
    assert "source-only review" in text
    assert "controller verified that all required CI passed" in text
    assert "Do not run or rerun tests or CI" in text
    assert "do not query or poll check state" in text
    assert "approval belongs to the pull request" in text
    assert "Check the head has not changed" not in text
    assert "If CI is pending" not in text
    assert "another session of the same model is not independent" in text
    assert "`factory:parked`" in text
    assert "**Comment**" in text


def test_incident_implementation_refers_instead_of_closing() -> None:
    assert "`Refs {ref}`" in " ".join(assign_task.STEPS["implement"])


def test_every_model_line_step_explains_an_unexposed_model() -> None:
    for kind in ("implement", "review", "review-findings", "ci-repair"):
        assert "`Model: <tool name> (model unavailable)`" in " ".join(assign_task.STEPS[kind]), kind


def test_review_assignment_footer_is_source_only() -> None:
    review = assign_task.comment("pr:7", "claude", "task", "<!-- m -->", kind="review")
    repair = assign_task.comment("pr:7", "claude", "task", "<!-- m -->", kind="ci-repair")
    assert "push nothing and edit no code" in review
    assert "Push to this item's branch" not in review
    assert "Push to this item's branch" in repair
