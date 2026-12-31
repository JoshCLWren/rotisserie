"""Trusted assignment lease verdicts and result-time ownership revalidation."""

from __future__ import annotations

import importlib
import importlib.util
import json
import sys
from pathlib import Path

import pytest
import yaml

import factory_assignment_lease as assignment_lease
from tests import turso_support as support

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / ".github" / "scripts"
WORKFLOW = ROOT.parent / ".github" / "workflows" / "free-model-factory-run.yml"


@pytest.fixture
def store(tmp_path, monkeypatch):
    with support.bound("file", tmp_path / "state.sqlite", monkeypatch) as pair:
        yield pair


def _claim(store, number: int = 77):
    db, repo = store
    worker = support.uncapped_workers(1)[0]
    token = importlib.import_module("factory_turso_leases").acquire_lease(repo, worker, [number])
    assert token
    return db, repo, worker, token


def test_verdict_clear_only_for_exact_own_active_claim(store):
    db, repo, worker, token = _claim(store)
    assert assignment_lease.assignment_lease_verdict(repo, worker, 77, token, [77]) == "clear"
    assert assignment_lease.verify_result_ownership(repo, worker, token, [77]) == {
        "verified": True, "verdict": "clear",
    }
    support.expire(db, repo, token)
    assert assignment_lease.assignment_lease_verdict(repo, worker, 77, token, [77]).startswith(
        "unavailable-with-evidence-"
    )
    assert assignment_lease.verify_result_ownership(repo, worker, token, [77]) == {
        "verified": False, "verdict": "unavailable-with-evidence-claim-is-no-longer-active",
    }


def test_foreign_worker_and_operation_holders_are_never_clear(store):
    _, repo, other_worker, other_token = _claim(store, number=99)
    verdict = assignment_lease.assignment_lease_verdict(repo, "1", 99, other_token, [99])
    assert verdict == "held-by-worker-" + other_worker
    operations = importlib.import_module("factory_turso_leases")
    token = operations.acquire_operation_lease(repo, "controller", 98)
    assert token
    verdict = assignment_lease.assignment_lease_verdict(repo, "1", 98, token, [98])
    assert verdict == "held-by-operation-controller"


def test_missing_target_row_and_required_unreadable_store_fail_closed(store, monkeypatch):
    _, repo, worker, token = _claim(store)
    assert assignment_lease.assignment_lease_verdict(repo, worker, 77, token, [77]) == "clear"
    assert assignment_lease.assignment_lease_verdict(repo, worker, 78, token, [78]).startswith(
        "unavailable-with-evidence-"
    )
    monkeypatch.setenv("FACTORY_STATE_REQUIRED", "true")
    monkeypatch.setattr(assignment_lease.ledger, "enabled", lambda: False)
    assert assignment_lease.assignment_lease_verdict(repo, worker, 77, token, [77]) == (
        "unavailable-with-evidence-factory-store-not-connected"
    )
    assert assignment_lease.verify_result_ownership(repo, worker, token, [77])["verified"] is False


def test_validate_assignment_fails_closed_on_held_or_unavailable_verdict(monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "factory_assignment_lease_controller", SCRIPTS / "factory-work-controller.py"
    )
    assert spec and spec.loader
    controller = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = controller
    spec.loader.exec_module(controller)
    context = {
        "worker": "9", "kind": "pr", "number": 77, "claim_id": "c",
        "stage": "factory:review", "head": "a" * 40, "branch": "factory/9-x",
    }
    monkeypatch.setattr(controller, "_active_claim", lambda *a: ("c", [77]))
    monkeypatch.setattr(controller, "target_json", lambda n: {
        "state": "open", "labels": [{"name": "factory:9"}, {"name": "factory:review"}],
    })
    monkeypatch.setattr(controller, "live_pr_state", lambda n: {
        "head": {"sha": "a" * 40, "ref": "factory/9-x"},
        "labels": [{"name": "factory:9"}, {"name": "factory:review"}],
        "mergeable": True,
    })
    monkeypatch.setattr(controller.factory_quick_checks, "review_ci_receipt", lambda *a: {
        "state": "passed",
    })
    monkeypatch.setattr(controller, "operator_forced_claim", lambda *a: False)
    for verdict in ("held-by-worker-4", "unavailable-with-evidence-lease-read-failed"):
        monkeypatch.setattr(controller, "assignment_lease_verdict", lambda *a, v=verdict: v)
        result = controller.validate_assignment("9", json.dumps(context))
        assert result["kind"] == "none"
        assert verdict in str(result["detail"])
    monkeypatch.setattr(controller, "assignment_lease_verdict", lambda *a: "clear")
    result = controller.validate_assignment("9", json.dumps(context))
    assert result["lease_verdict"] == "clear"


def test_result_acceptance_rejects_stale_receipt_and_ownership(store):
    db, repo, worker, token = _claim(store)
    leases = importlib.import_module("factory_turso_leases")
    released = {
        "status": "released", "claim_id": token, "claim_released": True,
        "released": [77], "already_released": [], "failed": [], "deferred": [],
        "labels_pending": [],
    }
    assert leases.confirmed_review_release(repo, worker, token, 77, {
        **released, "ownership_verified": False,
    }) is False
    support.expire(db, repo, token)
    assert assignment_lease.verify_result_ownership(repo, worker, token, [77])["verified"] is False


def test_demote_stale_review_result_is_guarded_by_live_head_and_owner():
    assignment = {
        "kind": "pr", "number": 77, "worker": "9", "head": "a" * 40,
    }
    calls: list[tuple[list[str], object]] = []
    pull = {
        "state": "open", "head": {"sha": "a" * 40},
        "labels": [
            {"name": "bug"}, {"name": "factory"}, {"name": "factory:9"},
            {"name": "factory:ready"}, {"name": "factory:available"},
        ],
    }

    def api(args, payload=None):
        calls.append((args, payload))
        if payload is None:
            return pull
        return {}

    result = assignment_lease.demote_stale_review_result(
        "acme/widgets", assignment, api=api
    )
    assert result["demoted"] is True
    assert calls[-1][0][-2:] == ["--method", "PUT"]
    labels = calls[-1][1]["labels"]
    assert "factory:unowned" in labels and "factory:review" in labels
    assert "factory:ready" not in labels and "factory:9" not in labels
    assert "bug" in labels

    calls.clear()
    pull["head"]["sha"] = "b" * 40
    assert assignment_lease.demote_stale_review_result(
        "acme/widgets", assignment, api=api
    ) == {"demoted": False, "reason": "head-moved"}
    assert calls and len(calls) == 1

    calls.clear()
    pull["head"]["sha"] = "a" * 40
    pull["labels"] = [{"name": "factory:4"}, {"name": "factory:ready"}]
    assert assignment_lease.demote_stale_review_result(
        "acme/widgets", assignment, api=api
    ) == {"demoted": False, "reason": "foreign-owner"}
    assert len(calls) == 1


def test_workflow_carries_trusted_verdict_and_revalidates_result():
    workflow = yaml.safe_load(WORKFLOW.read_text())
    preparation = workflow["jobs"]["validate_assignment"]
    factory = workflow["jobs"]["factory"]
    assert preparation["outputs"]["lease_verdict"] == "${{ steps.prepare.outputs.lease_verdict }}"
    assert factory["env"]["FACTORY_TRUSTED_LEASE_VERDICT"] == (
        "${{ needs.validate_assignment.outputs.lease_verdict || '' }}"
    )
    assert "FACTORY_TURSO" not in str(factory)
    confirm = next(
        step for step in workflow["jobs"]["release_post_session_lease"]["steps"]
        if step.get("id") == "confirm_release"
    )
    assert "demote_stale_review_result" in confirm["run"]
    assert "confirmed_review_release" in confirm["run"]
    release = next(
        step for step in workflow["jobs"]["release_post_session_lease"]["steps"]
        if "post-session-exit-run-${GITHUB_RUN_ID}" in step.get("run", "")
    )
    assert "factory-work-controller.py release" in release["run"]
    script = (SCRIPTS / "free-model-factory-validate-assignment.sh").read_text()
    assert "lease_verdict" in script and "Trusted assignment omitted a verified clear lease verdict" in script
