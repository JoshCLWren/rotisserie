"""Console readers of a head whose picked checks are green and full CI is absent."""

from __future__ import annotations

import subprocess
from datetime import UTC, datetime
from typing import Any, cast

import pytest

from rotisserie.factory_console.github import GitHub, GitHubError
from rotisserie.factory_console.service import (
    ci_watchdog,
    external_checks,
    handoff_receipt,
    pr_ready,
)

HEAD = "a" * 40
NOW = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)


def run(name: str, conclusion: str = "success") -> dict[str, Any]:
    return {"id": 1, "name": name, "status": "completed", "conclusion": conclusion}


class Hub:
    repo = "acme/widgets"

    def __init__(self, *checks: dict[str, Any], required: str = "") -> None:
        self.checks = list(checks)
        self.required = required
        self.ci_runs: list[dict[str, Any]] = []
        self.dispatched: list[object] = []

    def gh(self, *args: str, **_kwargs: object) -> str:
        assert args[:2] == ("pr", "checks")
        return self.required

    def repo_api(self, path: str, *, method: str = "GET", fields: object = None) -> object:
        if method == "POST":
            self.dispatched.append(fields)
            self.ci_runs.append({"status": "queued"})
            return {}
        if path.startswith("pulls/"):
            return {"state": "open", "head": {"sha": HEAD}}
        if path.startswith("git/ref/heads/"):
            return {"ref": "refs/heads/fix/a", "object": {"sha": HEAD}}
        if "check-runs" in path:
            return {"total_count": len(self.checks), "check_runs": self.checks}
        if path.startswith("actions/workflows/ci.yml/runs?"):
            return {"total_count": len(self.ci_runs), "workflow_runs": self.ci_runs}
        raise AssertionError(path)


def outcome(hub: Hub) -> str:
    return external_checks._required_checks_outcome(cast(GitHub, hub), 44)


@pytest.mark.parametrize("required", ["", "[]"])
def test_green_picked_checks_are_not_review_ready(required: str) -> None:
    assert outcome(Hub(run("Quick Checks"), required=required)) == "waiting"
    assert outcome(Hub(run("Quick Checks", "skipped"), required=required)) == "waiting"
    assert outcome(Hub(run("Lint"), required=required)) == "waiting"


@pytest.mark.parametrize("state", ["FAILURE", "SKIPPED", "NEUTRAL"])
def test_review_does_not_reserve_without_successful_required_checks(state: str) -> None:
    hub = Hub(required=f'[{{"state":"{state}"}}]')
    allowed, _ = external_checks.live_now(cast(GitHub, hub), "pr:44", "review", HEAD)
    assert not allowed


def test_a_reported_full_check_decides_and_errors_wait() -> None:
    assert outcome(Hub(run("Quick Checks"), required='[{"state":"FAILURE"}]')) == "failed"
    assert outcome(Hub(run("Quick Checks"), required='[{"state":"SUCCESS"}]')) == "passed"

    class Down(Hub):
        def gh(self, *args: str, **_kwargs: object) -> str:
            raise GitHubError("HTTP 502")

    assert outcome(Down(run("Quick Checks"))) == "waiting"


@pytest.mark.parametrize(
    ("status", "stdout", "stderr", "expected"),
    [
        (1, "", "no required checks reported", "[]"),
        (1, "", "HTTP 403: access denied", None),
        (1, "", "HTTP 502: unavailable", None),
        (1, "[]", "HTTP 502: unavailable", None),
        (0, "", "", None),
        (1, '[{"state":"FAILURE"}]', "", '[{"state":"FAILURE"}]'),
        (8, '[{"state":"PENDING"}]', "", '[{"state":"PENDING"}]'),
    ],
)
def test_console_required_check_lookup_preserves_transport_evidence(
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    stdout: str,
    stderr: str,
    expected: str | None,
) -> None:
    monkeypatch.setattr("shutil.which", lambda _: "gh")
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_args, **_kwargs: subprocess.CompletedProcess([], status, stdout, stderr),
    )
    github = GitHub("acme/widgets")
    if expected is None:
        with pytest.raises(RuntimeError):
            external_checks._required_check_rows(github, 44)
    else:
        assert external_checks._required_check_rows(github, 44) == expected


def test_a_handoff_on_picked_checks_goes_to_review_unverified() -> None:
    receipt = handoff_receipt.validate_publication(
        target="issue:7",
        worker="chatgpt",
        expected_head=HEAD,
        actual_head=HEAD,
        body="Closes #7",
        issue=7,
        labels=["factory:review", "via:chatgpt/gpt-5.2"],
        commit_models=["gpt-5.2"],
        declared_model="gpt-5.2",
        checks="review-ready",
        gates_complete=True,
    )
    assert receipt.blockers == ()
    assert receipt.state != handoff_receipt.VERIFIED
    assert receipt.next_owner == "factory review"


def test_picked_checks_alone_are_never_merge_ready() -> None:
    def ready(*checks: dict[str, Any]) -> str:
        counts, summary = pr_ready.summarize_runs(checks)
        return pr_ready.classify(
            base="main", draft=False, mergeable="MERGEABLE", counts=counts, ci_summary=summary
        )

    assert ready(run("Quick Checks")) == "pending"
    assert ready(run("Quick Checks"), run("CI Summary")) == "ready"


def scan(hub: Hub) -> list[ci_watchdog.CIProblem]:
    pull = ci_watchdog.WatchedPR(
        number=44,
        title="Fix",
        url="",
        head_sha=HEAD,
        head_branch="fix/a",
        head_repo=hub.repo,
        draft=False,
        labels=("factory:review",),
    )
    report = ci_watchdog.scan_reviewed_pr_ci(
        cast(GitHub, hub),
        now=NOW,
        pulls=[pull],
        runs_for_head={HEAD: hub.checks},
        queued_runs=[],
    )
    return list(report.prs)


def test_watchdog_leaves_green_picked_checks_to_the_reviewer() -> None:
    assert scan(Hub(run("Quick Checks"))) == []
    assert [row.problem for row in scan(Hub(run("Quick Checks", "skipped")))] == ["missing"]
    assert [row.problem for row in scan(Hub(run("Lint")))] == ["missing"]


def test_watchdog_does_not_dispatch_over_a_run_in_flight() -> None:
    hub = Hub(run("Lint"))
    problems = scan(hub)
    first, second = (ci_watchdog.retrigger_ci(cast(GitHub, hub), problems)[0].ok for _ in range(2))
    assert (first, second) == (True, False)
    assert hub.dispatched == [{"ref": "fix/a"}]
