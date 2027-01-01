"""Empty-diff pull requests close on the factory reconciliation cadence."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / ".github" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import factory_empty_pr_reconcile as empty  # noqa: E402

REPO = "acme/widgets"
DETAIL = re.compile(rf"^repos/{REPO}/pulls/(\d+)$")
FILES = re.compile(rf"^repos/{REPO}/pulls/(\d+)/files\?per_page=100$")


def pull_row(number: int, *, changed_files: object = 0, state: str = "open") -> dict[str, Any]:
    return {
        "number": number,
        "state": state,
        "changed_files": changed_files,
        "base": {"ref": "main"},
        "head": {"ref": f"factory/7-{number}-work"},
    }


def detail(number: int, *, changed_files: object = 0, state: str = "open") -> dict[str, Any]:
    return {
        "number": number,
        "state": state,
        "changed_files": changed_files,
        "base": {"ref": "main"},
        "head": {"ref": f"factory/7-{number}-work"},
    }


class FakeHub:
    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self.list_pages: list[list[dict[str, Any]]] | None = None
        self.details: dict[int, dict[str, Any]] = {}
        self.files: dict[int, object] = {}
        self.detail_errors: dict[int, str] = {}
        self.close_error: str | None = None
        self.close_sets_state = False
        self.json_calls: list[list[str]] = []
        self.commands: list[list[str]] = []
        self.close_calls: list[list[str]] = []
        self.closed: list[int] = []

    def gh_json(self, args: list[str], *, payload: object | None = None) -> object:
        self.json_calls.append(args)
        if args[:3] == ["api", "--paginate", "--slurp"] and args[3:] == [
            f"repos/{REPO}/pulls?state=open&per_page=100"
        ]:
            pages = self.list_pages if self.list_pages is not None else [self.rows]
            return [list(page) for page in pages]
        path = args[-1]
        match = DETAIL.match(path)
        if match:
            number = int(match.group(1))
            if number in self.detail_errors:
                raise empty.GitHubError(self.detail_errors[number])
            if number not in self.details:
                raise AssertionError(f"unexpected detail read for #{number}")
            return self.details[number]
        match = FILES.match(path)
        if match:
            number = int(match.group(1))
            if number not in self.files:
                raise AssertionError(f"unexpected files read for #{number}")
            return self.files[number]
        raise AssertionError(f"unexpected gh api call {args}")

    def gh(self, args: list[str], *, payload: object | None = None) -> str:
        self.commands.append(args)
        if args[:2] != ["pr", "close"]:
            raise AssertionError(f"unexpected gh command {args}")
        self.close_calls.append(args)
        number = int(args[2])
        if self.close_error is not None:
            if self.close_sets_state and number in self.details:
                self.details[number] = {**self.details[number], "state": "closed"}
            raise empty.GitHubError(self.close_error)
        self.closed.append(number)
        self.rows = [row for row in self.rows if row.get("number") != number]
        if number in self.details:
            self.details[number] = {**self.details[number], "state": "closed"}
        return ""


@pytest.fixture
def hub(monkeypatch: pytest.MonkeyPatch) -> FakeHub:
    fake = FakeHub()
    monkeypatch.setattr(empty, "gh_json", fake.gh_json)
    monkeypatch.setattr(empty, "gh", fake.gh)
    return fake


def test_empty_pr_closes_with_no_diff_comment_and_preserves_branch(hub: FakeHub) -> None:
    hub.rows = [pull_row(50, changed_files=0), pull_row(51, changed_files=2)]
    hub.details[50] = detail(50, changed_files=0)
    hub.files[50] = []

    result = empty.reconcile(REPO)

    assert result == {"closed": [50], "already_closed": [], "errors": []}
    assert hub.closed == [50]
    assert len(hub.close_calls) == 1
    args = hub.close_calls[0]
    assert args[:3] == ["pr", "close", "50"]
    assert args[args.index("--repo") + 1] == REPO
    assert "--delete-branch" not in args
    comment = args[args.index("--comment") + 1]
    assert "no diff against its base (`main`)" in comment
    assert "no diff to review or merge" in comment
    assert "branch, worktree and commits are preserved" in comment
    assert all("/pulls/51" not in " ".join(call) for call in hub.json_calls)
    assert all("issues" not in " ".join(call) for call in hub.json_calls + hub.commands)


def test_pr_with_any_real_diff_stays_open(hub: FakeHub) -> None:
    hub.rows = [
        pull_row(51, changed_files=2),
        {**pull_row(52), "changed_files": "missing"},
        pull_row(53, changed_files=0),
    ]
    hub.rows[1].pop("changed_files")
    hub.details[52] = detail(52, changed_files=1)
    hub.details[53] = detail(53, changed_files=0)
    # Inconsistent summary/files evidence is treated as a real diff, not closed.
    hub.files[53] = [{"filename": "src/app.py"}]

    result = empty.reconcile(REPO)

    assert result == {"closed": [], "already_closed": [], "errors": []}
    assert hub.closed == []
    assert hub.close_calls == []
    assert [call[-1] for call in hub.json_calls].count(f"repos/{REPO}/pulls/52") == 1
    assert [call[-1] for call in hub.json_calls].count(f"repos/{REPO}/pulls/53") == 1
    assert all("/pulls/51" not in " ".join(call) for call in hub.json_calls)


def test_pr_that_becomes_empty_after_base_moves_closes_on_next_pass(hub: FakeHub) -> None:
    hub.rows = [pull_row(60, changed_files=2)]
    hub.details[60] = detail(60, changed_files=2)
    hub.files[60] = [{"filename": "src/app.py"}]
    first = empty.reconcile(REPO)
    assert first == {"closed": [], "already_closed": [], "errors": []}
    assert hub.close_calls == []

    # The base catches up, or later commits leave no net change against it.
    hub.rows = [pull_row(60, changed_files=0)]
    hub.details[60] = detail(60, changed_files=0)
    hub.files[60] = []
    second = empty.reconcile(REPO)

    assert second == {"closed": [60], "already_closed": [], "errors": []}
    assert len(hub.close_calls) == 1
    assert "no diff against its base (`main`)" in hub.close_calls[0][-1]


def test_empty_pr_reconcile_is_idempotent_and_tolerates_already_closed(hub: FakeHub) -> None:
    hub.rows = [pull_row(61, changed_files=0)]
    hub.details[61] = detail(61, changed_files=0)
    hub.files[61] = []
    assert empty.reconcile(REPO)["closed"] == [61]
    after_first = len(hub.commands)
    assert empty.reconcile(REPO) == {"closed": [], "already_closed": [], "errors": []}
    assert len(hub.commands) == after_first
    assert len(hub.close_calls) == 1

    # A stale open row whose fresh detail says closed is tolerated silently.
    hub.rows = [pull_row(62, changed_files=0)]
    hub.details[62] = detail(62, changed_files=0, state="closed")
    assert empty.reconcile(REPO) == {"closed": [], "already_closed": [62], "errors": []}
    assert len(hub.close_calls) == 1

    # A concurrent close between revalidation and the close write is tolerated.
    hub.rows = [pull_row(63, changed_files=0)]
    hub.details[63] = detail(63, changed_files=0)
    hub.files[63] = []
    hub.close_error = "Pull request is closed"
    hub.close_sets_state = True
    assert empty.reconcile(REPO) == {"closed": [], "already_closed": [63], "errors": []}
    assert len(hub.close_calls) == 2


def test_unreadable_diff_evidence_fails_closed_without_closing(hub: FakeHub) -> None:
    hub.rows = [
        pull_row(70, changed_files=0),
        pull_row(71, changed_files=0),
    ]
    hub.detail_errors[70] = "GitHub unavailable"
    hub.details[71] = detail(71, changed_files=0)
    hub.files[71] = {"not": "a list"}

    result = empty.reconcile(REPO)

    assert result["closed"] == []
    assert result["already_closed"] == []
    assert [error["pr"] for error in result["errors"]] == [70, 71]
    assert hub.close_calls == []


def test_dry_run_reports_candidate_without_closing(hub: FakeHub) -> None:
    hub.rows = [pull_row(80, changed_files=0)]
    hub.details[80] = detail(80, changed_files=0)
    hub.files[80] = []

    result = empty.reconcile(REPO, dry_run=True)

    assert result == {
        "closed": [],
        "already_closed": [],
        "errors": [],
        "would_close": [80],
    }
    assert hub.close_calls == []


def test_paginated_pr_list_flattens_all_pages(hub: FakeHub) -> None:
    hub.list_pages = [[pull_row(90, changed_files=4)], [pull_row(91, changed_files=0)]]
    hub.details[91] = detail(91, changed_files=0)
    hub.files[91] = []

    assert empty.reconcile(REPO)["closed"] == [91]


def test_dispatcher_runs_empty_pr_reconcile_before_inventory_snapshot() -> None:
    workflow_path = SCRIPTS.parents[2] / ".github/workflows/fixed-model-factory-dispatch.yml"
    workflow = workflow_path.read_text()
    marker = "- name: Close open pull requests with no diff"
    assert "factory_empty_pr_reconcile.py reconcile" in workflow
    start = workflow.index(marker)
    header = workflow[start:].split("        run:", 1)[0]
    condition = (
        "if: steps.api_budget.outputs.allow == 'true' "
        "&& !(inputs.target || inputs.provider)"
    )
    assert condition in header
    assert "GH_TOKEN: ${{ github.token }}" in header
    assert start < workflow.index("- name: Capture scheduling inventory once")


def test_cli_prints_reconcile_summary(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls: list[tuple[str, bool]] = []

    def fake(repo: str, *, dry_run: bool = False) -> dict[str, Any]:
        calls.append((repo, dry_run))
        return {"closed": [5], "already_closed": [], "errors": []}

    monkeypatch.setattr(empty, "reconcile", fake)
    assert empty.main(["reconcile", "--repo", REPO]) == 0
    assert calls == [(REPO, False)]
    assert json.loads(capsys.readouterr().out) == {
        "closed": [5],
        "already_closed": [],
        "errors": [],
    }
