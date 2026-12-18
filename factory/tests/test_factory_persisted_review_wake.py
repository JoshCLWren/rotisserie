"""Exercise the production handoff and its trusted workflow ordering."""

from __future__ import annotations

import json
import os
import subprocess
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
    assert release_job["outputs"]["released"] == "${{ steps.release.outcome }}"
    release = next(s for s in release_job["steps"] if s.get("id") == "release")
    assert "factory-work-controller.py release" in release["run"]
    # PyYAML's default loader parses the Actions 'on' key as True.
    trigger = runner.get("on", runner.get(True))
    assert trigger["workflow_call"]["outputs"]["post_session_release"]["value"] == (
        "${{ jobs.release_post_session_lease.outputs.released }}"
    )
    assert "actions" not in release_job["permissions"]
    assert "factory-ready-merge-drain.yml" not in str(release_job)
    persist = workflow("free-model-factory-entry")["jobs"]["persist_outcome"]
    assert persist["needs"] == "run"
    assert persist["permissions"]["actions"] == "write"
    steps = persist["steps"]
    record = next(s for s in steps if s.get("id") == "persist_worker")
    assert "factory_state_ledger.py runtime-outcome" in record["run"]
    handoff = wake_step()
    assert steps.index(record) < steps.index(handoff)
    for gate in (
        "success()", "needs.run.result == 'success'",
        "needs.run.outputs.post_session_release == 'success'",
        "steps.persist_worker.outcome == 'success'", ".kind == 'pr'",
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
