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


GREEN_RUN = {
    "id": 71, "workflow": "ci.yml", "status": "completed", "conclusion": "success"
}
GREEN = {"state": "green", "sha": MAIN, "runs": [GREEN_RUN]}


def labels(*names: str) -> list[dict[str, str]]:
    return [{"name": name} for name in names]


def green_api():
    writes: list[tuple[str, str, object]] = []
    issues = [
        {
            "number": 21,
            "state": "open",
            "body": owner.MARK + f"\nMain commit: `{MAIN}`",
            "user": {"login": "github-actions[bot]"},
            "labels": labels("factory", "factory:unowned", "main-breakage"),
        },
        {
            "number": 22,
            "state": "open",
            "body": "Competing main repair",
            "labels": labels("factory", "factory:review", "main-breakage"),
        },
        {
            "number": 90,
            "state": "open",
            "body": "A PR returned by the issue query",
            "pull_request": {"url": "https://example.invalid"},
            "labels": labels("main-breakage"),
        },
    ]
    pulls = [
        {
            "number": 41,
            "state": "open",
            "body": "",
            "labels": labels("factory", "factory:ready", "main-breakage"),
            "head": {"ref": "factory/7-22-fix"},
        },
        {
            "number": 42,
            "state": "open",
            "body": "Fixes #21",
            "labels": labels("factory", "factory:local"),
            "head": {"ref": "factory/8-21-repair"},
        },
        {
            "number": 43,
            "state": "open",
            "body": "Closes #99",
            "labels": labels("factory", "factory:review"),
            "head": {"ref": "factory/9-99-other"},
        },
        {
            "number": 44,
            "state": "closed",
            "body": "Closes #21",
            "labels": labels("main-breakage"),
            "head": {"ref": "factory/10-21-old"},
        },
        {
            "number": 45,
            "state": "open",
            "body": "Does not fix #21",
            "labels": labels("factory", "factory:review"),
            "head": {"ref": "feature/mention"},
        },
        {
            "number": 46,
            "state": "open",
            "body": "Part of #21",
            "labels": labels("factory", "factory:review"),
            "head": {"ref": "factory/11-21-partial"},
        },
    ]

    def api(path: str, *, method: str = "GET", payload: object = None) -> object:
        if method != "GET":
            writes.append((path, method, payload))
            return {}
        if path == f"repos/{REPO}/commits/main":
            return {"sha": MAIN}
        if path == f"repos/{REPO}/issues?state=open&labels=main-breakage&per_page=100":
            return issues
        if path == f"repos/{REPO}/pulls?state=open&per_page=100":
            return pulls
        raise AssertionError(f"unexpected read {path}")

    return api, writes


def test_green_main_closes_canonical_competing_issues_and_prs(monkeypatch):
    api, writes = green_api()
    monkeypatch.setattr(owner.health, "_api", api)
    result = owner.ensure(REPO, GREEN)
    assert result == {
        "sha": MAIN,
        "closed_issues": [21, 22],
        "closed_prs": [41, 42],
    }
    touched = {" ".join((path, str(payload))) for path, _, payload in writes}
    assert not any("#43" in item or "/issues/43" in item for item in touched)
    assert not any("/issues/99" in item for item in touched)
    assert not any("/issues/44" in item or "/pulls/44" in item for item in touched)
    assert not any("/issues/45" in item or "/pulls/45" in item for item in touched)
    assert not any("/issues/46" in item or "/pulls/46" in item for item in touched)
    assert not any("/git/refs" in path or "delete" in path.lower() for path, _, _ in writes)

    comments = {
        path: str(payload["body"])
        for path, method, payload in writes
        if method == "POST" and isinstance(payload, dict) and "body" in payload
    }
    assert owner.MARK in comments[f"repos/{REPO}/issues/21/comments"]
    assert MAIN in comments[f"repos/{REPO}/issues/21/comments"]
    assert f"https://github.com/{REPO}/actions/runs/71" in comments[f"repos/{REPO}/issues/21/comments"]
    for number in (22, 41, 42):
        body = comments[f"repos/{REPO}/issues/{number}/comments"]
        assert "Main is green" in body and "superseded" in body

    issue_patches = {
        path: payload
        for path, method, payload in writes
        if method == "PATCH" and "/issues/" in path and isinstance(payload, dict)
    }
    canonical_labels = issue_patches[f"repos/{REPO}/issues/21"]["labels"]
    assert "ralph-status:done" in canonical_labels
    assert "factory:unowned" not in canonical_labels
    assert "main-breakage" in canonical_labels and "factory" in canonical_labels
    competing_labels = issue_patches[f"repos/{REPO}/issues/22"]["labels"]
    assert "ralph-status:done" in competing_labels
    assert "factory:review" not in competing_labels

    pull_closes = {
        path: payload
        for path, method, payload in writes
        if method == "PATCH" and "/pulls/" in path
    }
    assert set(pull_closes) == {f"repos/{REPO}/pulls/41", f"repos/{REPO}/pulls/42"}
    assert all(payload == {"state": "closed"} for payload in pull_closes.values())
    label_puts = {
        path: payload["labels"]
        for path, method, payload in writes
        if method == "PUT" and isinstance(payload, dict)
    }
    assert "ralph-status:done" in label_puts[f"repos/{REPO}/issues/41/labels"]
    assert "factory:ready" not in label_puts[f"repos/{REPO}/issues/41/labels"]
    assert "factory:local" not in label_puts[f"repos/{REPO}/issues/42/labels"]


@pytest.mark.parametrize("state", ["red", "pending", "unverified"])
def test_non_green_main_never_closes_anything(monkeypatch, state):
    api, writes = green_api()
    monkeypatch.setattr(owner.health, "_api", api)
    assert owner.close_superseded(REPO, {"state": state, "sha": MAIN, "runs": []}) == {}
    assert writes == []


def test_green_cleanup_is_idempotent_and_tolerates_already_closed_items(monkeypatch):
    state = {
        "issues": [
            {
                "number": 21,
                "state": "open",
                "body": owner.MARK,
                "labels": labels("factory", "factory:unowned", "main-breakage"),
            }
        ],
        "pulls": [
            {
                "number": 41,
                "state": "open",
                "body": "Closes #21",
                "labels": labels("factory", "factory:ready"),
                "head": {"ref": "factory/7-21-fix"},
            }
        ],
    }
    writes: list[tuple[str, str, object]] = []
    closed_race = {"value": False}

    def api(path: str, *, method: str = "GET", payload: object = None) -> object:
        if method != "GET":
            writes.append((path, method, payload))
            if method == "PATCH" and path == f"repos/{REPO}/issues/21":
                state["issues"][0]["state"] = "closed"
            if method == "PATCH" and path == f"repos/{REPO}/pulls/41":
                if closed_race["value"]:
                    raise owner.health.GitHubError("Pull request is closed")
                state["pulls"][0]["state"] = "closed"
            return {}
        if path == f"repos/{REPO}/commits/main":
            return {"sha": MAIN}
        if path == f"repos/{REPO}/issues?state=open&labels=main-breakage&per_page=100":
            return list(state["issues"])
        if path == f"repos/{REPO}/pulls?state=open&per_page=100":
            return list(state["pulls"])
        raise AssertionError(f"unexpected read {path}")

    monkeypatch.setattr(owner.health, "_api", api)
    first = owner.ensure(REPO, GREEN)
    assert first["closed_issues"] == [21] and first["closed_prs"] == [41]
    after_first = len(writes)
    assert owner.ensure(REPO, GREEN) == {}
    assert len(writes) == after_first

    # A concurrent closure between the listing and close is tolerated too.
    closed_race["value"] = True
    state["issues"][0]["state"] = "open"
    state["pulls"][0]["state"] = "open"
    racing = owner.ensure(REPO, GREEN)
    assert racing["closed_issues"] == [21] and racing["closed_prs"] == [41]


@pytest.mark.parametrize(
    "pull,expected",
    [
        ({"head": {"ref": "feature/mention"}, "body": "Does not fix #21"}, None),
        ({"head": {"ref": "feature/related"}, "body": "Related to #21."}, None),
        (
            {
                "head": {"ref": "factory/7-21-partial"},
                "body": "Part of #21",
            },
            None,
        ),
        ({"head": {"ref": "feature/title"}, "title": "Fixes #21", "body": ""}, None),
        ({"head": {"ref": "feature/foreign"}, "body": "Closes org/other#21"}, None),
        ({"head": {"ref": "feature/explicit"}, "body": "Fixes #21"}, 21),
        ({"head": {"ref": "factory/7-21-fix"}, "body": ""}, 21),
    ],
)
def test_main_repair_pr_links_ignore_negations_and_mere_mentions(pull, expected):
    assert owner._linked_issue(pull) == expected
