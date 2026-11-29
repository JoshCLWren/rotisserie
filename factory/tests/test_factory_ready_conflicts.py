"""Regression coverage for confirmed conflicts on ready PRs."""
from __future__ import annotations

import pytest

from test_factory_work_policy import policy, pr_fixture
from test_factory_work_controller import controller


@pytest.mark.parametrize("mergeable,merge_state,expected", [
    ("CONFLICTING", "DIRTY", True),
    ("MERGEABLE", "CLEAN", False),
    ("UNKNOWN", "UNKNOWN", False),
])
def test_ready_pr_conflict_remains_repairable(mergeable, merge_state, expected):
    pr = pr_fixture(number=6072, issue=4344,
                    labels=["factory", "factory:unowned", "factory:ready", "factory:approved"],
                    mergeable=mergeable, merge_state=merge_state)
    candidates = policy.build_candidates([], [pr])
    assert bool(candidates) is expected
    assert policy.factory_review_backlog_count([pr]) == int(expected)
    if expected:
        assert policy.completion_action_for(candidates[0].stage, candidates[0].conflicted) == "merge-conflict"


def test_owned_or_blocked_ready_conflict_is_not_assignable():
    for hold in ("factory:13", "agent:chatgpt", "factory:blocked"):
        pr = pr_fixture(number=6072, issue=4344,
                        labels=["factory", "factory:ready", hold],
                        mergeable="CONFLICTING", merge_state="DIRTY")
        assert not policy.build_candidates([], [pr])


@pytest.mark.parametrize("mergeable,merge_state,outcome,absent,expected", [
    (False, "dirty", "passed", False, True),
    (False, "dirty", "waiting", True, True),
    (False, "dirty", "waiting", False, False),
    (True, "clean", "passed", False, False),
    (None, "unknown", "passed", False, False),
])
def test_ready_conflict_live_guard(controller, monkeypatch, mergeable, merge_state, outcome, absent, expected):
    candidate = controller.Candidate("pr", 6072, 3, 0, "", stage="factory:ready", conflicted=True)
    monkeypatch.setattr(controller, "target_json", lambda _: {"labels": [{"name": "factory:ready"}]})
    monkeypatch.setattr(controller, "live_pr_state", lambda _: {"state": "open", "mergeable": mergeable, "mergeable_state": merge_state})
    monkeypatch.setattr(controller, "required_checks_outcome", lambda _: outcome)
    monkeypatch.setattr(controller, "conflicted_head_without_published_ci", lambda _: absent)
    assert controller.candidate_is_live_executable(candidate) is expected
