"""``baste why pr:N`` explains what stands between a pull request and a merge."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_factory_console import REPO, FakeGitHub, GitHub, invoke  # type: ignore[import-not-found]

HEAD = "a" * 40
OLD_HEAD = "b" * 40
OWNER = REPO.split("/", 1)[0]
REVIEWER = "claude-opus-5-5"


def _pull(
    *, base: str = "main", labels: list[str] | None = None, **extra: object
) -> dict[str, object]:
    return {
        "number": 41,
        "title": "Reuse warm cover pixels",
        "state": "open",
        "draft": False,
        "merged": False,
        "mergeable": True,
        "mergeable_state": "clean",
        "html_url": f"https://github.com/{REPO}/pull/41",
        "head": {"sha": HEAD},
        "commits": 1,
        "base": {"ref": base, "repo": {"default_branch": "main"}},
        "labels": [{"name": name} for name in labels or ["factory:unowned", "factory:review"]],
        **extra,
    }


def _run(
    run_id: int, name: str, status: str = "completed", conclusion: str | None = "success"
) -> dict[str, object]:
    return {"id": run_id, "name": name, "status": status, "conclusion": conclusion}


def _approval_comment(head: str) -> dict[str, object]:
    return {
        "user": {"login": OWNER},
        "author_association": "OWNER",
        "created_at": "2026-12-12T15:00:00Z",
        "body": f"Reviewed at {head}. Looks right.\n\nModel: {REVIEWER}\nVerdict: approve",
    }


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    gh = FakeGitHub()
    monkeypatch.setattr(
        GitHub,
        "_run",
        lambda self, args, stdin=None, allow_exit_one=False: gh(self, args, stdin=stdin),
    )
    gh.routes[r"issues/41$"] = {"number": 41, "pull_request": {}}
    gh.routes[r"pulls/41/commits"] = [
        {"sha": HEAD, "commit": {"message": "Implementation\n\nModel: gpt-5.2"}}
    ]
    gh.routes[r"pulls/41/reviews"] = []
    return gh


def _why(*args: str) -> tuple[int, dict[str, Any]]:
    code, out = invoke(["--json", "why", *args])
    return code, json.loads(out)


def test_approved_green_pr_is_ready_to_merge(fake: FakeGitHub) -> None:
    fake.routes[r"pulls/41$"] = _pull()
    fake.routes[r"commits/a+/check-runs"] = {
        "check_runs": [
            # A failed first attempt is superseded by its newer re-run.
            _run(10, "Frontend Unit Tests", conclusion="failure"),
            _run(11, "Frontend Unit Tests"),
            _run(12, "Lint"),
            _run(13, "Optional audit", conclusion="skipped"),
        ]
    }
    fake.routes[r"issues/41/comments"] = [_approval_comment(HEAD)]

    code, data = _why("pr:41")

    assert code == 0
    assert data["status"] == "mergeable"
    assert data["reasons"] == []
    assert data["checks"] == {"passed": 3, "failing": 0, "pending": 0}
    assert data["approval"]["approved"] is True
    assert data["approval"]["model"] == REVIEWER


def test_every_blocker_is_named_with_the_fix(fake: FakeGitHub) -> None:
    fake.routes[r"pulls/41$"] = _pull(
        base="factory/6722-cover-display-size",
        labels=["factory:local", "factory:unowned", "factory:review", "factory:local-dsv41"],
    )
    fake.routes[r"commits/a+/check-runs"] = {
        "check_runs": [
            _run(1, "Frontend Unit Tests (shard 2/3)", conclusion="failure"),
            _run(2, "Rust tests", status="in_progress", conclusion=None),
            _run(3, "Lint"),
        ]
    }
    # The only approval names an earlier head, so it does not count.
    fake.routes[r"issues/41/comments"] = [_approval_comment(OLD_HEAD)]

    code, data = _why("pr:41")

    assert code == 0
    assert data["status"] == "blocked"
    codes = {reason["code"] for reason in data["reasons"]}
    assert codes == {
        "stacked-base",
        "checks-failing",
        "checks-pending",
        "no-approval",
        "owner-conflict",
        "local-lease",
        "unknown-label",
    }
    text = " ".join(reason["text"] for reason in data["reasons"])
    assert "gh pr edit 41 --base main" in text
    assert "Frontend Unit Tests (shard 2/3)" in text
    assert "baste approve pr:41" in text
    assert "factory:local-dsv41" in text


def test_only_running_checks_means_waiting(fake: FakeGitHub) -> None:
    fake.routes[r"pulls/41$"] = _pull()
    fake.routes[r"commits/a+/check-runs"] = {
        "check_runs": [_run(1, "Lint"), _run(2, "Rust tests", status="queued", conclusion=None)]
    }
    fake.routes[r"issues/41/comments"] = [_approval_comment(HEAD)]

    code, data = _why("pr:41")

    assert code == 0
    assert data["status"] == "waiting"
    assert [reason["code"] for reason in data["reasons"]] == ["checks-pending"]


def test_a_bare_number_that_is_a_pr_gets_the_pr_answer(fake: FakeGitHub) -> None:
    fake.routes[r"pulls/41$"] = _pull(merged=True, merged_at="2026-12-12T16:00:00Z")

    code, out = invoke(["why", "41"])

    assert code == 0
    assert "PR #41" in out
    assert "merged" in out


def test_a_conflicting_draft_is_blocked(fake: FakeGitHub) -> None:
    fake.routes[r"pulls/41$"] = _pull(draft=True, mergeable=False, mergeable_state="dirty")
    fake.routes[r"commits/a+/check-runs"] = {"check_runs": [_run(1, "Lint")]}
    fake.routes[r"issues/41/comments"] = []

    _, data = _why("pr:41")

    codes = [reason["code"] for reason in data["reasons"]]
    assert data["status"] == "blocked"
    assert "draft" in codes and "conflict" in codes and "no-approval" in codes


def test_why_never_says_every_gate_passes_beside_a_failing_check(fake: FakeGitHub) -> None:
    fake.routes[r"pulls/41$"] = _pull(labels=["factory:unowned", "factory:ready"])
    fake.routes[r"commits/a+/check-runs"] = {
        "check_runs": [_run(1, "Rendered UI Audit (Chromium)", conclusion="failure")]
    }
    fake.routes[r"issues/41/comments"] = [_approval_comment(HEAD)]

    code, data = _why("pr:41")
    assert code == 0
    assert data["status"] == "blocked"
    assert "every merge gate passes" not in (data["next"] or "")
    code, out = invoke(["why", "pr:41"])
    assert code == 0
    assert "every merge gate passes" not in out
