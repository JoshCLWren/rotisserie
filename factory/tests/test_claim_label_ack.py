"""Dispatcher claim PUT acknowledgment loss: real controller, SQLite fence, fake GitHub."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests import turso_support as support

SCRIPTS = Path(__file__).resolve().parents[1] / ".github/scripts"
ISSUE, PR = 17, 18


@pytest.fixture(scope="module")
def controller():
    spec = importlib.util.spec_from_file_location("claim_ack_controller", SCRIPTS / "factory-work-controller.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def scenario(controller, monkeypatch, tmp_path, request):
    controller.trace.reset()
    request.addfinalizer(controller.trace.reset)
    with support.bound("file", tmp_path / "state.sqlite", monkeypatch) as (_db, repo):
        worker = support.uncapped_workers(1)[0]
        owner = f"factory:{worker}"
        c = controller
        monkeypatch.setattr(c, "REPO", repo)
        monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
        monkeypatch.delenv("FACTORY_DISCOVERY_DIR", raising=False)
        monkeypatch.setattr(c, "worker_has_active_lease", lambda w: False)
        monkeypatch.setattr(c, "candidate_is_live_executable", lambda cand: True)
        records = []
        monkeypatch.setattr(c, "record_controller_lease_activity", lambda *a, **k: records.append(a))
        remote = {
            n: {"number": n, "state": "open", "body": "Ordinary work.",
                "labels": [{"name": name} for name in ["factory:unowned", "design"]]}
            for n in (ISSUE, PR)
        }
        remote[PR]["pull_request"] = {}
        writes, reads = [], []
        state = SimpleNamespace(mode="applied", target=ISSUE, failed=False)
        def gh(cmd, **kw):
            # Exercise the actual controller adapter; no network or real labels.
            if cmd[:4] == ["gh", "api", "--method", "PUT"]:
                n = int(cmd[4].split("/")[-2])
                desired = json.loads(kw["input"])["labels"]
                writes.append((n, desired))
                if n != state.target:
                    remote[n]["labels"] = [{"name": name} for name in desired]
                    return subprocess.CompletedProcess(cmd, 0, "[]", "")
                assert not state.failed, "must not replay an ambiguous full-label PUT"
                state.failed = True
                if state.mode == "timeout":
                    raise subprocess.TimeoutExpired(cmd, 2)
                if state.mode == "denied":
                    return subprocess.CompletedProcess(cmd, 1, "", "HTTP 403: forbidden")
                if state.mode not in ("absent", "socket"):
                    remote[n]["labels"] = [{"name": name} for name in desired]
                if state.mode == "outside":
                    remote[n]["labels"].append({"name": "agent:outside"})
                if state.mode == "owner-replaced":
                    remote[n]["labels"] = [{"name": "factory:11"}]
                if state.mode == "closed":
                    remote[n]["state"] = "closed"
                if state.mode == "hold":
                    remote[n]["body"] = "<!-- factory-execution:manual-only -->"
                if state.mode == "blocked":
                    remote[n]["labels"].append({"name": "factory:blocked"})
                if state.mode == "drift":
                    remote[n]["labels"].append({"name": "unrelated-user-label"})
                if state.mode == "expired":
                    claim = c.worker_claim(repo, worker, active_only=True)
                    assert claim
                    support.expire(_db, repo, claim[0])
                if state.mode == "fence-unavailable":
                    def broken(*a, **k):
                        raise support.libsql.StoreError("synthetic unavailable store")
                    monkeypatch.setattr(c, "worker_claim", broken)
                stderr = "connection reset" if state.mode == "socket" else "unexpected end of JSON input"
                return subprocess.CompletedProcess(cmd, 1, "", stderr)
            assert cmd[:2] == ["gh", "api"] and len(cmd) == 3
            n = int(cmd[2].rsplit("/", 1)[1])
            reads.append(n)
            if state.failed and n == state.target:
                if state.mode == "unreadable":
                    return subprocess.CompletedProcess(cmd, 0, "not JSON", "")
                if state.mode == "empty":
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                if state.mode == "bad-state":
                    return subprocess.CompletedProcess(cmd, 0, json.dumps({**remote[n], "state": {}}), "")
                if state.mode == "bad-target":
                    return subprocess.CompletedProcess(cmd, 0, json.dumps({**remote[n], "number": n + 99}), "")
            return subprocess.CompletedProcess(cmd, 0, json.dumps(remote[n]), "")
        monkeypatch.setattr(c.subprocess, "run", gh)
        candidate = c.Candidate("pr", PR, 2, 3, "2026-08-16T12:00:00Z", linked_issue=ISSUE)
        yield SimpleNamespace(c=c, state=state, repo=repo, worker=worker, owner=owner,
                              candidate=candidate, writes=writes, reads=reads, remote=remote, records=records,
                              claim=lambda: c.factory_state_ledger.worker_claim(repo, worker))


@pytest.mark.parametrize("target", [ISSUE, PR])
def test_unknown_ack_with_exact_live_projection_finishes_same_claim(scenario, target):
    s = scenario
    s.state.target = target
    assert s.c.assign_candidate(s.candidate, s.worker)
    assert [n for n, _ in s.writes] == [ISSUE, PR]
    assert [a[0] for a in s.records] == [ISSUE, PR]
    assert s.claim()[1] == [ISSUE, PR]
    assert all(names == ["design", "factory", s.owner] for _, names in s.writes)


@pytest.mark.parametrize(("mode", "retained"), [
    ("absent", False), ("owner-replaced", False), ("timeout", True), ("socket", True),
    ("unreadable", True), ("empty", True), ("bad-state", True), ("bad-target", True), ("blocked", True),
    ("outside", True), ("hold", True), ("drift", True), ("closed", True),
    ("expired", True), ("fence-unavailable", True),
])
def test_unknown_or_conflicting_projection_never_hands_off_or_overwrites(scenario, mode, retained):
    s = scenario
    s.state.mode = mode
    assert s.c.assign_candidate(s.candidate, s.worker) is False
    assert len(s.writes) == 1 and not s.records
    assert bool(s.claim()) is retained


def test_negative_second_write_keeps_the_pair_fenced_instead_of_blind_rollback(scenario):
    s = scenario
    s.state.target = PR
    s.state.mode = "absent"
    assert not s.c.assign_candidate(s.candidate, s.worker)
    assert [n for n, _ in s.writes] == [ISSUE, PR]
    assert [a[0] for a in s.records] == [ISSUE]
    assert s.claim()[1] == [ISSUE, PR]


def test_authorization_failure_remains_visible_and_is_not_assumed_applied(scenario):
    s = scenario
    s.state.mode = "denied"
    with pytest.raises(s.c.factory_crash.GitHubCallError, match="HTTP 403"):
        s.c.assign_candidate(s.candidate, s.worker)
    assert len(s.writes) == 1 and s.claim() is None and not s.records


def test_dispatcher_entrypoint_names_affected_candidate_without_crashing(scenario, monkeypatch, capsys):
    s, c = scenario, scenario.c
    s.state.mode = "absent"
    head = "a" * 40
    s.candidate = c.Candidate(
        "pr", PR, 2, 3, "2026-08-16T12:00:00Z", linked_issue=ISSUE, stage="factory:review"
    )
    # Keep the routine exact-head/action gate real before reaching the ambiguous PUT.
    s.remote[PR]["labels"].append({"name": "factory:review"})
    monkeypatch.setattr(
        c, "live_pr_state", lambda n: {
            "head": {"sha": head}, "mergeable": True, "mergeable_state": "CLEAN",
            "labels": s.remote[n]["labels"],
        },
    )
    monkeypatch.setattr(c, "worker_skip_reason", lambda w: None)
    monkeypatch.setattr(c, "is_authorized_fixed_worker", lambda w: True)
    monkeypatch.setattr(c, "list_issues", lambda: [])
    monkeypatch.setattr(c, "list_prs", lambda: [{"number": PR, "headRefOid": head}])
    monkeypatch.setattr(c.factory_dispatch_holds, "stamp", lambda repo, prs, issues: prs)
    monkeypatch.setattr(c.factory_issue_intake_guard, "request_splits_gh", lambda *_: None)
    monkeypatch.setattr(c, "load_no_diff_attempt_records", lambda: [])
    monkeypatch.setattr(c, "ready_pool", lambda *a, **k: SimpleNamespace(candidates=[s.candidate]))
    monkeypatch.setattr(c, "resolve_review_head_contributors", lambda candidates, prs: candidates)
    monkeypatch.setattr(c, "order_candidates_for_worker", lambda candidates, w: candidates)
    monkeypatch.setattr(sys, "argv", ["factory-work-controller", "assign", "--worker", s.worker, "--batch-reconciled"])
    assert c.main() == 0
    response = json.loads(capsys.readouterr().out)
    assert response["kind"] == "none" and "claim labels #17: absent" in response["detail"]
    assert len(s.writes) == 1 and s.claim() is None and not s.records


def test_new_owner_seen_inside_writer_is_never_overwritten(scenario, monkeypatch):
    s, c = scenario, scenario.c
    initial = c.target_still_unowned
    probes = 0
    def race(n):
        nonlocal probes
        allowed = initial(n)
        if n == ISSUE:
            probes += 1
            if probes == 2:
                s.remote[n]["labels"] = [{"name": "factory:11"}]
        return allowed
    monkeypatch.setattr(c, "target_still_unowned", race)
    assert not c.assign_candidate(s.candidate, s.worker)
    assert not s.writes and not s.records and s.claim() is None
    assert s.remote[ISSUE]["labels"] == [{"name": "factory:11"}]


def test_ordinary_fixed_owner_label_maintenance_keeps_existing_retry_policy(scenario, monkeypatch):
    s, c = scenario, scenario.c
    calls = []
    monkeypatch.setenv("FACTORY_GH_RETRY_DELAYS", "0")
    def transient_then_ok(command, **kw):
        calls.append(command)
        return subprocess.CompletedProcess(command, int(len(calls) == 1), "", "unexpected end of JSON input")
    monkeypatch.setattr(c.subprocess, "run", transient_then_ok)
    c.run_gh(["api", "--method", "PUT", f"repos/{s.repo}/issues/17/labels", "--input", "-"],
             input_json={"labels": ["factory", s.owner]})
    assert len(calls) == 2
