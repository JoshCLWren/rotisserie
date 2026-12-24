"""Read-only checkpoint retirement preview: focus on retention and fail-closed reads."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import pytest

from rotisserie.factory_console.service.checkpoint_github import InventoryError, inventory
from rotisserie.factory_console.service.checkpoint_retention import PREFIX, Candidate, plan

SHA = "a" * 40
REPO = "owner/project"
ISSUE = PREFIX + "issue-3/factory-model/45"
PR = PREFIX + "issue-unknown-pr-4/factory-model/46"


def fixture() -> dict[str, object]:
    def worker(number: int) -> dict[str, object]:
        return {
            "id": number,
            "event": "workflow_dispatch",
            "head_branch": "main",
            "path": ".github/workflows/free-model-factory-entry.yml",
            "repository": {"full_name": REPO},
            "head_repository": {"full_name": REPO},
            "status": "completed",
        }

    return {
        "branches?per_page=100": [
            [{"name": ISSUE, "commit": {"sha": SHA}}],
            [{"name": PR, "commit": {"sha": SHA}}],
        ],
        "pulls?state=open&per_page=100": [[]],
        "issues/3": {"number": 3, "state": "closed"},
        "pulls/4": {"number": 4, "state": "closed", "merged": True},
        "actions/runs/45": worker(45),
        "actions/runs/46": worker(46),
    }


def transport(data: dict[str, object]) -> Callable[..., str]:
    def read(*args: str) -> str:
        path = args[-1].removeprefix(f"repos/{REPO}/")
        assert args == (
            "api",
            "--hostname",
            "github.com",
            *(("--paginate", "--slurp") if "per_page" in path else ()),
            f"repos/{REPO}/{path}",
        )
        value = data[path]
        if isinstance(value, Exception):
            raise value
        return json.dumps(value)

    return read


def test_closed_issue_and_merged_pr_report_exact_observed_tips() -> None:
    assert inventory(REPO, transport(fixture())).candidates == (
        Candidate(ISSUE, SHA),
        Candidate(PR, SHA),
    )


@pytest.mark.parametrize("endpoint", ["issues/3", "pulls/4"])
def test_open_job_is_kept(endpoint: str) -> None:
    data = fixture()
    data[endpoint] = {"number": int(endpoint[-1]), "state": "open"}
    result = inventory(REPO, transport(data))
    assert result.reasons == {"open-job": 1, "closed-job": 1}


def test_open_pr_on_later_page_protects_a_closed_issues_checkpoint() -> None:
    data = fixture()
    data["pulls?state=open&per_page=100"] = [
        [{"head": {"ref": "other"}}],
        [{"head": {"ref": ISSUE}}],
    ]
    result = inventory(REPO, transport(data))
    assert result.candidates == (Candidate(PR, SHA),)
    assert result.reasons["open-pr-head"] == 1


@pytest.mark.parametrize("status", ["queued", "in_progress", "waiting", "requested", "pending"])
def test_nonterminal_run_kept(status: str) -> None:
    data = fixture()
    row = data["actions/runs/45"]
    assert isinstance(row, dict)
    row["status"] = status
    result = inventory(REPO, transport(data))
    assert result.candidates == (Candidate(PR, SHA),)


def test_untrusted_worker_or_unmatched_name_kept() -> None:
    data = fixture()
    row = data["actions/runs/45"]
    assert isinstance(row, dict)
    row["head_repository"] = {"full_name": "fork/project"}
    assert inventory(REPO, transport(data)).candidates == (Candidate(PR, SHA),)
    branches = {PREFIX + "45": SHA, "main": SHA, PREFIX + "issue-3/factory-model/no-run": SHA}
    assert plan(branches, set(), lambda *_: "closed", lambda _: "completed").reasons == {
        "unmatched": 2
    }


@pytest.mark.parametrize(
    "endpoint",
    [
        "pulls?state=open&per_page=100",
        "actions/runs/46",
        "pulls/4",
        "branches?per_page=100",
    ],
)
def test_partial_read_never_returns_a_partial_plan(endpoint: str) -> None:
    data = fixture()
    data[endpoint] = RuntimeError("partial GitHub response")
    with pytest.raises(RuntimeError, match="partial GitHub"):
        inventory(REPO, transport(data))


@pytest.mark.parametrize("field", ["event", "head_branch"])
def test_missing_worker_identity_invalidates_the_whole_preview(field: str) -> None:
    data = fixture()
    row = data["actions/runs/46"]
    assert isinstance(row, dict)
    del row[field]
    with pytest.raises(InventoryError, match="Missing GitHub string"):
        inventory(REPO, transport(data))


@pytest.mark.parametrize("field", ["event", "head_branch"])
@pytest.mark.parametrize("value", [None, "", " ", 46, [], {}])
def test_malformed_worker_identity_invalidates_the_whole_preview(field: str, value: object) -> None:
    data = fixture()
    row = data["actions/runs/46"]
    assert isinstance(row, dict)
    row[field] = value
    with pytest.raises(InventoryError, match="Missing GitHub string"):
        inventory(REPO, transport(data))


@pytest.mark.parametrize(
    ("field", "value"), [("event", "pull_request"), ("head_branch", "feature")]
)
def test_known_nonmatching_worker_identity_retains_that_checkpoint(field: str, value: str) -> None:
    data = fixture()
    row = data["actions/runs/46"]
    assert isinstance(row, dict)
    row[field] = value
    assert inventory(REPO, transport(data)).candidates == (Candidate(ISSUE, SHA),)


def test_known_foreign_run_does_not_excuse_missing_identity() -> None:
    data = fixture()
    row = data["actions/runs/46"]
    assert isinstance(row, dict)
    row["head_repository"] = {"full_name": "fork/project"}
    del row["event"]
    with pytest.raises(InventoryError, match="Missing GitHub string"):
        inventory(REPO, transport(data))


def test_malformed_page_or_missing_sha_fails_closed() -> None:
    data = fixture()
    data["branches?per_page=100"] = [[], {"message": "not a page"}]
    with pytest.raises(InventoryError, match="pagination"):
        inventory(REPO, transport(data))
    data["branches?per_page=100"] = [[{"name": ISSUE, "commit": {}}]]
    with pytest.raises(InventoryError, match="Missing GitHub string"):
        inventory(REPO, transport(data))


def test_preview_cannot_apply_or_mutate() -> None:
    from rotisserie.baste import parser

    cli = parser()
    assert cli.parse_args(["factory", "checkpoint-cleanup", "--dry-run"]).dry_run
    with pytest.raises(SystemExit):
        cli.parse_args(["factory", "checkpoint-cleanup", "--apply"])


def test_baste_reports_complete_fixture_and_changes_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    from rotisserie.baste import main
    from rotisserie.factory_console.github import GitHub

    # Exercise the real parser, dispatcher, JSON renderer and policy. The only
    # replacement is the GitHub transport, whose fixture rejects non-GET calls.
    data = fixture()
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    monkeypatch.setattr(GitHub, "gh", lambda self, *args: transport(data)(*args))
    assert main(["checkpoint-cleanup", "--repo", REPO, "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["counts"] == {"closed-job": 2}
    assert result["would_delete"] == [{"name": ISSUE, "sha": SHA}, {"name": PR, "sha": SHA}]


def test_baste_refuses_any_deletion_preview_on_incomplete_worker_evidence(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    from rotisserie.baste import main
    from rotisserie.factory_console.github import GitHub

    data = fixture()
    row = data["actions/runs/46"]
    assert isinstance(row, dict)
    del row["event"]
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    monkeypatch.setattr(GitHub, "gh", lambda self, *args: transport(data)(*args))
    assert main(["checkpoint-cleanup", "--repo", REPO, "--json"]) != 0
    output = capsys.readouterr()
    assert "would_delete" not in output.out
    assert "Missing GitHub string" in output.out + output.err
