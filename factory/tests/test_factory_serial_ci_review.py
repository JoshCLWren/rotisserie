"""Serial CI, then source review, then merge eligibility (#887).

Required CI green before any source-review dispatch. Once approved at PR
level (#886), a moved head never reopens review: mechanical current-head
checks decide merge eligibility.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from pytest import MonkeyPatch

SCRIPTS = Path(__file__).resolve().parents[1] / ".github" / "scripts"
sys.path.insert(0, str(SCRIPTS))
HEAD = "a" * 40
MOVED = "b" * 40


def load(name: str, filename: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def work() -> ModuleType:
    return load("factory_work_controller_serial", "factory-work-controller.py")


@pytest.fixture(scope="module")
def review() -> ModuleType:
    return load("factory_review_controller_serial", "factory-review-controller.py")


def review_candidate(work: ModuleType, *, conflicted: bool = False) -> Any:
    return work.Candidate(
        "pr", 887, 3, 0, "2026-12-24T00:00:00Z",
        stage="factory:review", conflicted=conflicted,
    )


@pytest.mark.parametrize("outcome", ["waiting", "failed"])
def test_review_not_dispatched_until_required_ci_passes(
    work: ModuleType, monkeypatch: MonkeyPatch, outcome: str
) -> None:
    monkeypatch.setattr(
        work, "target_json", lambda n: {"labels": [{"name": "factory:review"}]}
    )
    monkeypatch.setattr(work.factory_quick_checks, "review_ci_receipt", lambda *_: None)
    assert not work.candidate_is_live_executable(review_candidate(work))


def test_review_dispatched_after_required_ci_passes(
    work: ModuleType, monkeypatch: MonkeyPatch
) -> None:
    monkeypatch.setattr(
        work, "target_json", lambda n: {"labels": [{"name": "factory:review"}]}
    )
    monkeypatch.setattr(work.factory_quick_checks, "review_ci_receipt", lambda *_: {"state": "passed"})
    assert work.candidate_is_live_executable(review_candidate(work))


def test_conflicted_review_candidate_is_repair_not_review(
    work: ModuleType, monkeypatch: MonkeyPatch
) -> None:
    monkeypatch.setattr(
        work, "target_json", lambda n: {"labels": [{"name": "factory:review"}]}
    )
    monkeypatch.setattr(work, "required_checks_outcome", lambda n: "failed")
    assert work.candidate_is_live_executable(review_candidate(work, conflicted=True))


def ci_payload(head: str = HEAD) -> dict[str, Any]:
    return {
        "state": "OPEN",
        "headRefOid": head,
        "headRefName": "factory/1-887-worker",
        "body": "Part of #887.",
        "labels": [
            {"name": "factory"},
            {"name": "factory:unowned"},
            {"name": "factory:ci"},
        ],
    }


def approved_reconcile(
    review: ModuleType, monkeypatch: MonkeyPatch, *, current_head: str = HEAD
) -> list[tuple[int, str, str]]:
    transitions: list[tuple[int, str, str]] = []
    heads = iter([ci_payload(), ci_payload(current_head)])
    monkeypatch.setattr(review, "pr_json", lambda _pr: next(heads))
    monkeypatch.setattr(review, "outside_claim", lambda _pr, _payload: None)
    monkeypatch.setattr(
        review, "required_checks_gate",
        lambda _pr: {"decision": "pass", "reason": "green"},
    )
    monkeypatch.setattr(
        review.factory_approval, "formal_pr_approval",
        lambda *a, **k: {"approved": True, "status": "approved",
                         "reviewed_sha": "c" * 40},
    )
    monkeypatch.setattr(
        review, "mechanical_merge_gate",
        lambda _pr, _head: {"decision": "pass", "reason": "mergeable"},
    )
    monkeypatch.setattr(
        review, "replace_factory_labels",
        lambda pr, owner, stage: transitions.append((pr, owner, stage)),
    )
    monkeypatch.setattr(
        review, "review_eligibility",
        lambda *a, **k: pytest.fail("approved PR must not re-enter source review"),
    )
    return transitions


def test_approved_pr_goes_ready_without_re_review(
    review: ModuleType, monkeypatch: MonkeyPatch
) -> None:
    transitions = approved_reconcile(review, monkeypatch)
    result = review.reconcile_ci_pr(887)
    assert result["status"] == "ready"
    assert transitions == [(887, "factory:unowned", "factory:ready")]


def test_approved_pr_head_moved_rechecks_ci_not_review(
    review: ModuleType, monkeypatch: MonkeyPatch
) -> None:
    transitions = approved_reconcile(review, monkeypatch, current_head=MOVED)
    result = review.reconcile_ci_pr(887)
    assert result["status"] == "retry-ci"
    assert transitions == []
