"""Exercise the production handoff and its trusted workflow ordering."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
from types import SimpleNamespace
from pathlib import Path

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github/workflows"
HEAD = "a" * 40


def workflow(name):
    return yaml.safe_load((WORKFLOWS / f"{name}.yml").read_text())


def test_dispatch_only_after_successful_release_and_persistence():
    runner = workflow("free-model-factory-run")
    release_job = runner["jobs"]["release_post_session_lease"]
    assert release_job["outputs"]["released"] == "${{ steps.confirm_release.outputs.confirmed }}"
    release = next(s for s in release_job["steps"] if s.get("id") == "release")
    assert "factory-work-controller.py release" in release["run"]
    confirm = next(s for s in release_job["steps"] if s.get("id") == "confirm_release")
    assert "confirmed_review_release" in confirm["run"]
    assert "review-release.json" in release["run"] and "review-release.json" in confirm["run"]
    # PyYAML's default loader parses the Actions 'on' key as True.
    trigger = runner.get("on", runner.get(True))
    assert trigger["workflow_call"]["outputs"]["post_session_release"]["value"] == (
        "${{ jobs.release_post_session_lease.outputs.released }}"
    )
    # actions:read only: receipt step reads this run's own factory job log before
    # release; splitting it out would duplicate trusted setup and add a runner.
    assert release_job["permissions"]["actions"] == "read"
    assert "factory-ready-merge-drain.yml" not in str(release_job)
    persist = workflow("free-model-factory-entry")["jobs"]["persist_outcome"]
    assert persist["needs"] == "run"
    assert persist["permissions"]["actions"] == "write"
    steps = persist["steps"]
    record = next(s for s in steps if s.get("id") == "persist_worker")
    script = record["run"]
    order = ["factory_state_ledger.py runtime-outcome", "recorded_runtime_outcome_for_head(",
             'print("recorded=true"', 'if [[ "$verdict" == failed ]]']
    assert [script.index(piece) for piece in order] == sorted(script.index(piece) for piece in order)
    handoff = wake_step()
    assert steps.index(record) < steps.index(handoff)
    for gate in (
        "!cancelled()", "needs.run.result == 'success'",
        "needs.run.outputs.post_session_release == 'true'",
        "steps.persist_worker.outputs.recorded == 'true'", ".kind == 'pr'",
    ):
        assert gate in handoff["if"]
    assert not handoff.get("continue-on-error")
    outside = workflow("factory-issue-pr-state-reconciler")["jobs"]["reconcile"]
    dispatch = next(
        s for s in outside["steps"] if "Dispatch immediate merge drain" in s.get("name", "")
    )
    assert "steps.promote.outputs.promoted == 'true'" in dispatch["if"]
    assert 'gh workflow run factory-ready-merge-drain.yml' in dispatch["run"]
    assert "if gh" not in dispatch["run"] and "||" not in dispatch["run"]


def wake_step():
    steps = workflow("free-model-factory-entry")["jobs"]["persist_outcome"]["steps"]
    name = "Wake canonical merge drain for a persisted review"
    return next(s for s in steps if s.get("name") == name)


@pytest.mark.parametrize(("change", "dispatch"), [
    ({}, True), ({"state": "closed"}, False), ({"draft": True}, False),
    ({"head": {"sha": "b" * 40}}, False), ({"labels": [{"name": "factory:review"}]}, False),
    ({"labels": [{"name": "factory:ready-ish"}]}, False),
])
def test_exact_open_ready_head_wakes_canonical_workflow(tmp_path, change, dispatch):
    pull = {
        "state": "open", "draft": False, "head": {"sha": HEAD},
        "labels": [{"name": "factory:ready"}],
    }
    pull.update(change)
    gh = tmp_path / "gh"
    gh.write_text(
        '#!/bin/sh\nif [ "$1" = api ]; then printf "%s\\n" "$PULL"; '
        'else echo "$*" >> "$CALLS"; fi\n'
    )
    gh.chmod(0o755)
    calls = tmp_path / "calls"
    env = {
        **os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "GITHUB_REPOSITORY": "example/repo", "PULL": json.dumps(pull), "CALLS": str(calls),
        "FACTORY_ASSIGNMENT": json.dumps({"number": 7, "head": HEAD}),
    }
    subprocess.run(["bash", "-c", wake_step()["run"]], env=env, check=True)
    assert (calls.read_text().splitlines() if calls.exists() else []) == (
        ["workflow run factory-ready-merge-drain.yml --repo example/repo --ref main"]
        if dispatch else []
    )


def test_promotion_write_failure_is_not_an_ineligible_success(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "factory/.github/scripts"))
    import factory_outside_approval as outside

    monkeypatch.setattr(outside, "promote", lambda *_: {"promoted": False, "error": True})
    assert outside.main(["promote", "--pr", "7", "--repo", "example/repo"]) == 1
    monkeypatch.setattr(outside, "promote", lambda *_: {"promoted": False, "reason": "no approval"})
    assert outside.main(["promote", "--pr", "7", "--repo", "example/repo"]) == 0


def test_cleanup_receipt_requires_exact_transactional_release(monkeypatch, capsys):
    monkeypatch.syspath_prepend(str(ROOT / "factory/.github/scripts"))
    import factory_gh_budget as budget
    import factory_turso_leases as leases

    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE factory_state_events(repo, origin, event_type, worker, claim_id, event_id, detail)")
    db.execute("CREATE TABLE factory_lease(lease_key)")
    monkeypatch.setattr(leases.core, "enabled", lambda: True)
    # Production read() returns rows, unlike sqlite3.execute()'s cursor.
    monkeypatch.setattr(leases.core, "store", lambda: SimpleNamespace(
        read=lambda sql, args: db.execute(sql, args).fetchall(),
    ))
    repo, worker, token, number = "example/repo", "9", "original", 37

    def confirmed(receipt):
        return leases.confirmed_review_release(repo, worker, token, number, receipt)

    stale = {"status": "stale_completion", "released": []}
    released = {"status": "released", "claim_id": token, "claim_released": True,
                "released": [number], "already_released": [], "failed": [],
                "deferred": [], "labels_pending": []}
    assert not confirmed(stale) and not confirmed(released)
    db.execute("INSERT INTO factory_state_events VALUES (?, ?, ?, ?, ?, ?, ?)",
               (repo, leases.ORIGIN, "worker_released", worker, token, f"released:{token}",
                json.dumps({"targets": [number]})))
    assert confirmed(released) and confirmed(stale)
    def depleted():
        raise budget.GitHubBudgetExhausted("test quota")

    assert budget.degraded_cli(depleted, json_out=True) == 0
    assert not confirmed(json.loads(capsys.readouterr().out))
    for rejected in (None, {}, {"status": "deferred", "reason": "quota"},
                     {**released, "claim_id": "successor"}, {**released, "released": [99]},
                     {**released, "labels_pending": [number]}):
        assert not confirmed(rejected)
    for key in (leases._keys(repo, worker, [])[0], leases._target_key(repo, number)):
        db.execute("INSERT INTO factory_lease VALUES (?)", (key,))
        assert not confirmed(stale) and not confirmed(released)
        db.execute("DELETE FROM factory_lease")
    db.execute("UPDATE factory_state_events SET detail = ?", ('{"targets":[38]}',))
    assert not confirmed(stale)


def test_provider_failure_with_exact_persisted_review_can_wake(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "factory/.github/scripts"))
    import factory_turso_events as events

    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE factory_state_events(event_id, repo, origin, run_id TEXT, worker, event_type, detail)")
    monkeypatch.setattr(events.core, "enabled", lambda: True)
    monkeypatch.setattr(events.core, "store", lambda: SimpleNamespace(
        read=lambda sql, args: db.execute(sql, args).fetchall(),
    ))
    args = ("example/repo", "50389605751", "1327811785100", HEAD, 7352)
    assert not events.recorded_runtime_outcome_for_head(*args)
    db.execute("INSERT INTO factory_state_events VALUES (?, ?, ?, ?, ?, ?, ?)", (
        f"runtime:{args[1]}", args[0], events.ORIGIN, args[1], args[2], "worker_failed",
        json.dumps({"head": HEAD, "assigned_number": 7352, "outcome_class": "provider_failure", "action_kind": "review"}),
    ))
    assert events.recorded_runtime_outcome_for_head(*args)
    assert not events.recorded_runtime_outcome_for_head(*args[:3], "b" * 40, 7352)
    assert not events.recorded_runtime_outcome_for_head(args[0], "50389605752", *args[2:])
    assert not events.recorded_runtime_outcome_for_head(args[0], args[1], "42", HEAD, 7352)
    assert not events.recorded_runtime_outcome_for_head(*args[:4], 7353)
    db.execute("UPDATE factory_state_events SET origin = 'unknown'")
    assert not events.recorded_runtime_outcome_for_head(*args)
