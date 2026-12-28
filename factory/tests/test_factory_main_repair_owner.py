"""One leased main repair, without concealing another diagnostic in the same job."""

import multiprocessing
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import pytest

from tests import turso_support as support

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".github" / "scripts"))
import factory_main_repair_diagnostics as diag
import factory_main_repair_owner as owner

REPO = "org/repo"
MAIN, HEAD, BLOB = [c * 40 for c in "abc"]
RED = {"state": "red", "sha": MAIN, "runs": [{"workflow": "ci.yml", "id": 71,
                                             "status": "completed", "conclusion": "failure"}]}


def test_concurrent_publication_and_lost_response_do_not_duplicate(monkeypatch):
    posted = []
    decisions = iter((True, False))
    monkeypatch.setattr(owner, "failure_runs", lambda *_: [{"id": 71}])
    monkeypatch.setattr(owner, "trusted_issue", lambda *_: None)
    monkeypatch.setattr(owner.health, "main_sha", lambda *_: MAIN)
    monkeypatch.setattr(owner, "reserve", lambda *_: next(decisions))

    def create(path, *, method, payload):
        assert path == f"repos/{REPO}/issues" and method == "POST"
        assert owner.MARK in payload["body"] and "main-breakage" in payload["labels"]
        posted.append(payload)
        raise owner.health.GitHubError("ambiguous response")

    monkeypatch.setattr(owner.health, "_api", create)
    with pytest.raises(owner.health.GitHubError, match="ambiguous"):
        owner.ensure(REPO, RED)
    assert "not acquired" in owner.ensure(REPO, RED)["state"]
    assert len(posted) == 1


def test_existing_ticket_is_the_lease_target_not_another_issue(monkeypatch):
    monkeypatch.setattr(owner, "failure_runs", lambda *_: [{"id": 71}])
    monkeypatch.setattr(owner, "trusted_issue", lambda *_: {"number": 21, "body": MAIN + "/actions/runs/71"})
    monkeypatch.setattr(owner.health, "main_sha", lambda *_: MAIN)
    monkeypatch.setattr(owner, "reserve", lambda *_: pytest.fail("must use existing lease target"))
    monkeypatch.setattr(owner, "reconcile_ready_repair", lambda repo, sha, issue: 41 if (repo, sha, issue) == (REPO, MAIN, 21) else pytest.fail("wrong incident"))
    assert owner.ensure(REPO, RED) == {"issue": 21, "state": "existing", "repair_pr": 41}


def test_a_failed_run_on_another_branch_is_not_main_red(monkeypatch):
    run = {"head_sha": MAIN, "head_branch": "preview", "status": "completed", "event": "push",
           "conclusion": "failure", "repository": {"full_name": REPO}, "path": ".github/workflows/ci.yml"}
    monkeypatch.setattr(owner.health, "_api", lambda _: run)
    assert owner.failure_runs(REPO, RED) == []


def test_manual_main_breakage_work_is_not_stolen(monkeypatch):
    monkeypatch.setattr(owner.health, "_api", lambda _: [{"number": 90, "body": owner.MARK,
                                                          "user": {"login": "contributor"}}])
    with pytest.raises(owner.health.GitHubError, match="no new owner"):
        owner.trusted_issue(REPO)


def error(message, line=12):
    return {"annotation_level": "failure", "path": "client/a.ts", "start_line": line,
            "end_line": line, "message": message}


@pytest.mark.parametrize("mutate,matched", [
    ("", True), ("message", False), ("source", False), ("workflow", False), ("head-race", False),
])
def test_handoff_only_exact_diagnostic_not_whole_red_job(monkeypatch, mutate, matched):
    monkeypatch.setattr(diag, "trusted_issue", lambda _: {"number": 31})
    mains = iter((MAIN, "f" * 40 if mutate == "head-race" else MAIN))
    monkeypatch.setattr(diag.gh, "main_sha", lambda _: next(mains))
    monkeypatch.setattr(diag.gh, "evaluate", lambda *_: RED)
    monkeypatch.setattr(diag, "failure_runs", lambda *_: [{"id": 71, "workflow_id": 1}])
    monkeypatch.setattr(diag, "check_runs", lambda _, sha: [
        {"id": 17, "run": 71, "name": "compile"} if sha == MAIN
        else {"id": 88, "run": 82, "name": "compile"}])

    def get(path):
        if path.endswith("/actions/runs/82"):
            return {"head_sha": HEAD, "workflow_id": 2 if mutate == "workflow" else 1,
                    "event": "pull_request", "head_repository": {"full_name": REPO}}
        if "/contents/" in path:
            return {"type": "file", "sha": HEAD if mutate == "source" and path.endswith(HEAD) else BLOB}
        if "/17/annotations" in path:
            return [error("TS1234: Main defect")]
        assert "/88/annotations" in path
        return [error("TS1234: Other defect" if mutate == "message" else "TS1234: Main defect"),
                error("TS2345: PR introduced this", line=20), error("Process exited 1", line=40)]

    monkeypatch.setattr(diag.gh, "_api", get)
    result = diag.evidence(REPO, HEAD, 1234)
    if not matched:
        assert result == {}
    else:
        assert result == {"issue": 31, "main": MAIN, "diagnostics": [
            {"check": 88, "path": "client/a.ts", "start": 12, "end": 12,
             "code": "TS1234", "main_run": 71}]}


def test_two_drains_reserving_same_main_failure_only_one_can_publish(tmp_path, monkeypatch):
    path = tmp_path / "state.sqlite"
    with support.bound("file", path, monkeypatch) as (db, repo):
        env = support.environment("file", path)
        with ProcessPoolExecutor(max_workers=2, mp_context=multiprocessing.get_context("spawn")) as pool:
            futures = [pool.submit(support.in_child, env, owner.reserve, repo, MAIN) for _ in range(2)]
            assert sorted(f.result() for f in futures) == [False, True]
        assert support.count(db, "SELECT count(*) AS n FROM factory_state_events WHERE repo=:r", r=repo) == 1


@pytest.mark.parametrize("condition,expected", [
    ("valid", 41), ("already-labeled", None), ("owned", None),
    ("hold", None), ("head-moved", None), ("main-moved", None),
    ("foreign", None), ("draft", None), ("ambiguous", None),
    ("truncated", None), ("missing", None), ("graphql-error", None),
    ("not-ready", None),
])
def test_only_unique_native_ready_closer_inherits_main_repair(monkeypatch, condition, expected):
    node = {
        "number": 41, "state": "OPEN", "isDraft": condition == "draft",
        "baseRefName": "main", "headRefOid": HEAD,
        "repository": {"nameWithOwner": REPO},
        "headRepository": {"nameWithOwner": "other/repo" if condition == "foreign" else REPO},
    }
    nodes = [] if condition == "missing" else [node]
    if condition == "ambiguous":
        nodes.append({**node, "number": 42})
    connection = {"pageInfo": {"hasNextPage": condition == "truncated"}, "nodes": nodes}
    graph = {"data": {"repository": {"issue": {"closedByPullRequestsReferences": connection}}}}
    if condition == "graphql-error":
        graph["errors"] = [{"message": "incomplete"}]
    labels = ["factory", "factory:ready", "factory:unowned"]
    if condition == "already-labeled":
        labels.append("main-breakage")
    elif condition == "owned":
        labels.append("factory:123")
    elif condition == "hold":
        labels.append("factory:changes-requested")
    elif condition == "not-ready":
        labels.remove("factory:ready")
    pull = {
        "state": "open", "draft": False,
        "labels": [{"name": label} for label in labels],
        "base": {"ref": "main", "repo": {"full_name": REPO}},
        "head": {"sha": BLOB if condition == "head-moved" else HEAD, "repo": {"full_name": REPO}},
    }
    writes = []

    def api(path, *, method="GET", payload=None):
        if path == "graphql":
            assert method == "POST"
            assert payload["variables"] == {"o": "org", "n": "repo", "i": 21}
            return graph
        if path == f"repos/{REPO}/pulls/41":
            return pull
        assert path == f"repos/{REPO}/issues/41/labels" and method == "POST"
        writes.append(payload)
        return []

    monkeypatch.setattr(owner.health, "_api", api)
    monkeypatch.setattr(owner.health, "main_sha", lambda _: BLOB if condition == "main-moved" else MAIN)
    assert owner.reconcile_ready_repair(REPO, MAIN, 21) == expected
    assert writes == ([{"labels": ["main-breakage"]}] if expected else [])
