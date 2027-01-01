"""Production recovery closes competing repair PRs only after proven health."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / ".github" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import factory_deploy_repair_prs as cleanup  # noqa: E402


@pytest.fixture
def recovery(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "factory_deploy_recovery_cleanup", SCRIPTS / "factory_deploy_recovery.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def labels(*names: str) -> list[dict[str, str]]:
    return [{"name": name} for name in names]


def successful_run() -> dict[str, object]:
    return {
        "id": 11,
        "name": "Deploy Production",
        "head_branch": "main",
        "head_sha": "a" * 40,
        "status": "completed",
        "conclusion": "success",
        "updated_at": "2026-11-08T11:00:00Z",
        "html_url": "https://github.com/example/repo/actions/runs/11",
        "jobs": [
            {
                "name": "Migrate Neon and deploy exact main SHA",
                "conclusion": "success",
                "steps": [
                    {"name": "Smoke production Rust health", "conclusion": "success"},
                    {
                        "name": "Smoke production rejected login on the Rust runtime",
                        "conclusion": "success",
                    },
                ],
            }
        ],
    }


def test_success_closes_competing_deploy_fix_prs_only_for_failure_window(
    recovery: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = successful_run()
    incidents = [
        {
            "number": 8,
            "body": recovery.MARKER,
            "createdAt": "2026-11-08T10:05:00Z",
            "labels": labels("factory:local", "deploy-fix"),
        }
    ]
    pulls = [
        {
            "number": 50,
            "state": "open",
            "body": "",
            "created_at": "2026-11-08T10:20:00Z",
            "labels": labels("factory", "factory:ready"),
            "head": {"ref": "factory/7-8-fix"},
        },
        {
            "number": 51,
            "state": "open",
            "body": "Another fix",
            "created_at": "2026-11-08T10:30:00Z",
            "labels": labels("factory", "factory:review", "deploy-fix"),
        },
        {
            "number": 52,
            "state": "open",
            "body": "Old deploy-fix",
            "created_at": "2026-11-08T09:00:00Z",
            "labels": labels("factory", "factory:review", "deploy-fix"),
        },
        {
            "number": 53,
            "state": "open",
            "body": "Unrelated change",
            "created_at": "2026-11-08T10:30:00Z",
            "labels": labels("factory", "factory:review"),
        },
        {
            "number": 54,
            "state": "closed",
            "body": "Already closed",
            "created_at": "2026-11-08T10:30:00Z",
            "labels": labels("deploy-fix"),
        },
        {
            "number": 55,
            "state": "open",
            "body": "Closes #8",
            "created_at": "2026-11-08T10:40:00Z",
            "labels": labels("factory"),
        },
        {
            "number": 56,
            "state": "open",
            "body": "Later deploy fix",
            "created_at": "2026-11-08T11:05:00Z",
            "labels": labels("factory", "factory:review", "deploy-fix"),
        },
    ]
    calls: list[list[str]] = []

    def gh_json(arguments: list[str]) -> object:
        calls.append(arguments)
        if arguments and arguments[0] == "api" and "deploy-production.yml/runs" in arguments[-1]:
            return {"workflow_runs": [run]}
        if arguments[:2] == ["issue", "list"]:
            return incidents
        if arguments and arguments[0] == "api" and "pulls?state=open" in arguments[-1]:
            return pulls
        return {}

    monkeypatch.setattr(recovery, "gh_json", gh_json)
    recovery.reconcile("example/repo")

    closed = {
        arguments[3]
        for arguments in calls
        if arguments[:3] == ["api", "--method", "PATCH"]
        and "/pulls/" in arguments[3]
        and "state=closed" in arguments
    }
    assert closed == {
        "repos/example/repo/pulls/50",
        "repos/example/repo/pulls/51",
        "repos/example/repo/pulls/55",
    }
    joined = "\n".join(" ".join(arguments) for arguments in calls)
    for untouched in (52, 53, 54, 56):
        assert f"/pulls/{untouched}" not in joined
    assert "refs/heads" not in joined and "delete" not in joined.lower()

    comments = {
        arguments[3]: arguments
        for arguments in calls
        if arguments[:3] == ["api", "--method", "POST"]
        and arguments[3].endswith("/comments")
    }
    for number in (50, 51, 55):
        body = next(arg for arg in comments[f"repos/example/repo/issues/{number}/comments"] if arg.startswith("body="))
        assert run["html_url"] in body and "superseded" in body

    label_puts = {
        arguments[3]: arguments
        for arguments in calls
        if arguments[:3] == ["api", "--method", "PUT"]
        and arguments[3].endswith("/labels")
    }
    for number in (50, 51, 55):
        arguments = label_puts[f"repos/example/repo/issues/{number}/labels"]
        assert "labels[]=ralph-status:done" in arguments
        assert not any(value.startswith("labels[]=factory:") for value in arguments)

    incident_close = next(
        arguments
        for arguments in calls
        if "repos/example/repo/issues/8" in " ".join(arguments)
        and "PATCH" in arguments
    )
    assert "state=closed" in incident_close
    assert "labels[]=ralph-status:done" in incident_close
    assert not any("factory:local" in value for value in incident_close)


def test_repeated_recovery_closes_nothing_and_skips_already_closed_prs() -> None:
    state = {
        "pulls": [
            {
                "number": 50,
                "state": "open",
                "body": "",
                "created_at": "2026-11-08T10:20:00Z",
                "labels": labels("deploy-fix"),
                "head": {"ref": "factory/7-8-fix"},
            }
        ]
    }
    calls: list[list[str]] = []

    def gh_json(arguments: list[str]) -> object:
        calls.append(arguments)
        if arguments and arguments[0] == "api" and "pulls?state=open" in arguments[-1]:
            return list(state["pulls"])
        if arguments[:3] == ["api", "--method", "PATCH"] and "/pulls/" in arguments[3]:
            state["pulls"][0]["state"] = "closed"
        return {}

    incident = [{"number": 8, "body": "x", "createdAt": "2026-11-08T10:05:00Z"}]
    run = successful_run()
    assert cleanup.close_competing_prs("example/repo", run, incident, gh_json) == [50]
    count = len(calls)
    assert cleanup.close_competing_prs("example/repo", run, incident, gh_json) == []
    assert len(calls) == count + 1
    assert sum(1 for arguments in calls if "/pulls/50" in " ".join(arguments) and "PATCH" in arguments) == 1


def test_failed_deploy_never_closes_repair_prs(
    recovery: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = {**successful_run(), "conclusion": "failure"}
    calls: list[list[str]] = []

    def gh_json(arguments: list[str]) -> object:
        calls.append(arguments)
        if arguments and arguments[0] == "api" and "deploy-production.yml/runs" in arguments[-1]:
            return {"workflow_runs": [run]}
        if arguments[:2] == ["issue", "list"]:
            return []
        return {}

    monkeypatch.setattr(recovery, "gh_json", gh_json)
    recovery.reconcile("example/repo")
    assert not any("pulls?state=open" in " ".join(arguments) for arguments in calls)
    assert not any("/pulls/" in " ".join(arguments) for arguments in calls)


def test_healthy_repo_with_no_incident_closes_no_deploy_fix_prs(
    recovery: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An empty incident list never authorizes label-based PR closure."""
    run = successful_run()
    calls: list[list[str]] = []

    def gh_json(arguments: list[str]) -> object:
        calls.append(arguments)
        if arguments and arguments[0] == "api" and "deploy-production.yml/runs" in arguments[-1]:
            return {"workflow_runs": [run]}
        if arguments[:2] == ["issue", "list"]:
            return []
        if arguments and arguments[0] == "api" and "pulls?state=open" in arguments[-1]:
            return [
                {
                    "number": 57,
                    "state": "open",
                    "body": "Outstanding fix",
                    "created_at": "2026-11-08T10:30:00Z",
                    "labels": labels("factory", "factory:review", "deploy-fix"),
                }
            ]
        return {}

    monkeypatch.setattr(recovery, "gh_json", gh_json)
    recovery.reconcile("example/repo")

    assert not any("--method" in call for call in calls)
    assert not any("/pulls/57" in " ".join(call) for call in calls)


def test_label_based_deploy_fix_requires_created_inside_incident_window() -> None:
    run = successful_run()
    incidents = [{"number": 8, "createdAt": "2026-11-08T10:05:00Z"}]
    pulls = [
        {
            "number": 51,
            "state": "open",
            "created_at": "2026-11-08T10:30:00Z",
            "labels": labels("deploy-fix"),
        },
        {
            "number": 52,
            "state": "open",
            "created_at": "2026-11-08T11:05:00Z",
            "labels": labels("deploy-fix"),
        },
        {
            "number": 53,
            "state": "open",
            "labels": labels("deploy-fix"),
        },
        {
            "number": 54,
            "state": "open",
            "created_at": "2026-11-08T11:05:00Z",
            "body": "Closes #8",
            "labels": labels("factory"),
        },
    ]

    selected = cleanup.competing_pulls(pulls, incidents, run)

    assert [pull["number"] for pull in selected] == [51, 54]
    assert cleanup.competing_pulls(pulls, [], run) == []


def test_mentions_and_negations_do_not_link_deploy_repair_prs() -> None:
    assert cleanup.linked_issue(
        {"head": {"ref": "feature/mention"}, "body": "Does not fix #8"}
    ) is None
    assert cleanup.linked_issue(
        {"head": {"ref": "feature/related"}, "body": "Related to #8."}
    ) is None
    assert cleanup.linked_issue(
        {
            "head": {"ref": "factory/7-8-partial"},
            "body": "Part of #8",
        }
    ) is None
    assert cleanup.linked_issue(
        {"head": {"ref": "feature/title"}, "title": "Fixes #8", "body": ""}
    ) is None
    assert cleanup.linked_issue(
        {"head": {"ref": "feature/explicit"}, "body": "Closes #8"}
    ) == 8


@pytest.mark.parametrize(
    "payload",
    [
        {"not": "a list"},
        [{"number": 1}, "not an object"],
        [{"number": number} for number in range(100)],
    ],
)
def test_open_repair_prs_fails_closed_on_malformed_or_truncated_listing(
    payload: object,
) -> None:
    with pytest.raises(cleanup.GitHubError):
        cleanup.open_repair_prs("example/repo", lambda arguments: payload)
