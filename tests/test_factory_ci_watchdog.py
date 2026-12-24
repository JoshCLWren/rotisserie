"""CI watchdog: reviewed PRs with deadlocked CI Summary and ghost queued runs."""

from __future__ import annotations

import io
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from rotisserie import cli
from rotisserie.factory_console import commands
from rotisserie.factory_console.github import GitHub
from rotisserie.factory_console.service import checks, ci_watchdog, workflow_runs

NOW = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
ROOT = Path(__file__).resolve().parents[1]
RUNS = "actions/workflows/ci.yml/runs?head_sha={}&per_page=100&page=1"


def pr(
    number: int,
    *,
    labels: list[str] | None = None,
    draft: bool = False,
    head: str = "abc1234def5678",
    branch: str = "feat/fix",
) -> ci_watchdog.WatchedPR:
    return ci_watchdog.WatchedPR(
        number=number,
        title=f"PR {number}",
        url=f"https://github.com/acme/widgets/pull/{number}",
        head_sha=head,
        head_branch=branch,
        head_repo="acme/widgets",
        draft=draft,
        labels=tuple(labels or ["factory", "factory:review", "factory:unowned"]),
    )


def check_run(
    name: str = "CI Summary",
    *,
    status: str = "completed",
    conclusion: str = "success",
    started_at: str = "2026-12-18T11:40:00Z",
    html_url: str = "https://github.com/acme/widgets/actions/runs/1/job/2",
    run_id: int = 100,
) -> dict[str, Any]:
    return {
        "id": run_id,
        "name": name,
        "status": status,
        "conclusion": conclusion,
        "started_at": started_at,
        "html_url": html_url,
    }


def wf_run(
    run_id: int,
    *,
    status: str = "queued",
    conclusion: str = "",
    event: str = "workflow_dispatch",
    created: str = "2026-12-18T11:00:00Z",
    workflow_file: str = "ci.yml",
    branch: str = "feat/fix",
    head: str = "abc1234def5678",
) -> workflow_runs.WorkflowRun:
    return workflow_runs.WorkflowRun(
        id=run_id,
        workflow="ci",
        workflow_file=workflow_file,
        title="CI",
        event=event,
        status=status,
        conclusion=conclusion,
        branch=branch,
        head_sha=head,
        created_at=created,
        updated_at=created,
        url=f"https://github.com/acme/widgets/actions/runs/{run_id}",
        run_attempt=1,
        duration_seconds=None,
    )


def test_review_watch_candidate_selects_review_and_unowned_review_ready() -> None:
    assert ci_watchdog.is_review_watch_candidate(
        ["factory", "factory:review", "factory:unowned"], draft=False
    )
    assert ci_watchdog.is_review_watch_candidate(["factory", "factory:review"], draft=False)


@pytest.mark.parametrize(
    "labels,draft",
    [
        (["factory", "factory:review", "factory:unowned"], True),
        (["factory", "factory:review", "factory:building"], False),
        (["factory", "factory:review", "factory:changes-requested"], False),
        (["factory", "factory:building", "factory:unowned"], False),
        (["factory", "factory:ready"], False),
        ([], False),
    ],
)
def test_review_watch_candidate_excludes_non_reviewable_states(
    labels: list[str], draft: bool
) -> None:
    assert not ci_watchdog.is_review_watch_candidate(labels, draft=draft)


def test_classify_ci_summary_missing() -> None:
    problem, status, conclusion, url, age = ci_watchdog.classify_ci_summary(
        [], now=NOW, stalled_after_seconds=30 * 60
    )
    assert problem == "missing"
    assert status == ""
    assert conclusion == ""
    assert url == ""
    assert age is None


def test_classify_ci_summary_cancelled() -> None:
    runs = [check_run(status="completed", conclusion="cancelled")]
    problem, status, conclusion, url, age = ci_watchdog.classify_ci_summary(
        runs, now=NOW, stalled_after_seconds=30 * 60
    )
    assert problem == "cancelled"
    assert status == "completed"
    assert conclusion == "cancelled"
    assert url.endswith("/job/2")


def test_classify_ci_summary_failed() -> None:
    runs = [check_run(status="completed", conclusion="failure")]
    problem, _status, conclusion, _url, _age = ci_watchdog.classify_ci_summary(
        runs, now=NOW, stalled_after_seconds=30 * 60
    )
    assert problem == "failed"
    assert conclusion == "failure"


def test_classify_ci_summary_stalled_pending() -> None:
    runs = [check_run(status="in_progress", conclusion="", started_at="2026-12-18T10:00:00Z")]
    problem, status, _conclusion, _url, age = ci_watchdog.classify_ci_summary(
        runs, now=NOW, stalled_after_seconds=30 * 60
    )
    assert problem == "stalled"
    assert status == "in_progress"
    assert age == 7200


def test_classify_ci_summary_pending_but_recent_is_not_stalled() -> None:
    runs = [check_run(status="queued", conclusion="", started_at="2026-12-18T11:50:00Z")]
    problem, status, _conclusion, _url, age = ci_watchdog.classify_ci_summary(
        runs, now=NOW, stalled_after_seconds=30 * 60
    )
    assert problem == ""
    assert status == "queued"
    assert age == 600


def test_classify_ci_summary_success_is_ok() -> None:
    runs = [check_run(status="completed", conclusion="success")]
    problem, *_rest = ci_watchdog.classify_ci_summary(runs, now=NOW, stalled_after_seconds=30 * 60)
    assert problem == ""


def test_classify_ci_summary_ignores_other_checks() -> None:
    runs = [check_run(name="build", status="completed", conclusion="failure")]
    problem, *_rest = ci_watchdog.classify_ci_summary(runs, now=NOW, stalled_after_seconds=30 * 60)
    assert problem == "missing"


def test_find_ghost_queued_runs_filters_old_workflow_dispatch_ci() -> None:
    runs = [
        wf_run(1, event="workflow_dispatch", created="2026-12-18T10:00:00Z"),  # old ghost
        wf_run(2, event="workflow_dispatch", created="2026-12-18T11:50:00Z"),  # recent
        wf_run(3, event="push", created="2026-12-18T10:00:00Z"),  # not dispatch
        wf_run(
            4,
            event="workflow_dispatch",
            created="2026-12-18T10:00:00Z",
            workflow_file="release.yml",
        ),
        wf_run(
            5,
            event="workflow_dispatch",
            created="2026-12-18T10:00:00Z",
            status="in_progress",
        ),
    ]
    ghosts = ci_watchdog.find_ghost_queued_runs(
        runs, now=NOW, older_than_seconds=30 * 60, workflow_file="ci.yml", event="workflow_dispatch"
    )
    assert [run.id for run in ghosts] == [1]


def test_scan_reviewed_pr_ci_reports_missing_cancelled_and_ghosts() -> None:
    pulls = [
        pr(10, head="head-missing", branch="fix/a"),
        pr(11, head="head-cancelled", branch="fix/b"),
        pr(12, head="head-ok", branch="fix/c"),
        pr(13, head="head-draft", branch="fix/d", draft=True),
        pr(
            14,
            head="head-building",
            branch="fix/e",
            labels=["factory", "factory:review", "factory:building"],
        ),
    ]
    runs_for_head = {
        "head-missing": [],
        "head-cancelled": [check_run(status="completed", conclusion="cancelled")],
        "head-ok": [check_run(status="completed", conclusion="success")],
        "head-draft": [],
        "head-building": [],
    }
    report = ci_watchdog.scan_reviewed_pr_ci(
        FakeGitHub(),  # type: ignore[arg-type]
        now=NOW,
        stalled_minutes=30,
        ghost_minutes=30,
        pulls=pulls,
        runs_for_head=runs_for_head,
        queued_runs=[wf_run(99, created="2026-12-18T09:00:00Z")],
    )
    assert report.scanned_prs == 3
    assert [(row.pr, row.problem) for row in report.prs] == [(10, "missing"), (11, "cancelled")]
    assert report.prs[0].retriggerable is True
    assert report.prs[1].retriggerable is True
    assert [run.id for run in report.ghost_runs] == [99]


class FakeGitHub:
    repo = "acme/widgets"

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, Any] | None]] = []
        self.tips = {"fix/a": "abc12345", "fix/c": "fff99990"}

    def repo_api(self, path: str, method: str = "GET", fields: dict[str, Any] | None = None) -> Any:
        self.calls.append((path, method, fields))
        if path.startswith("git/ref/heads/"):
            branch = path.removeprefix("git/ref/heads/")
            return {"ref": f"refs/heads/{branch}", "object": {"sha": self.tips.get(branch)}}
        if path.startswith("actions/workflows/ci.yml/runs?head_sha="):
            return {"total_count": 0, "workflow_runs": []}
        return {}


def test_retrigger_ci_dispatches_only_retriggerable_missing_cancelled() -> None:
    gh = FakeGitHub()
    problems = [
        ci_watchdog.CIProblem(
            pr=10,
            title="A",
            url="u",
            head_sha="abc12345",
            head_branch="fix/a",
            head_repo="acme/widgets",
            problem="missing",
            check_name="CI Summary",
            check_status="",
            check_conclusion="",
            check_url="",
            retriggerable=True,
            action="dispatch",
        ),
        ci_watchdog.CIProblem(
            pr=11,
            title="B",
            url="u",
            head_sha="def67890",
            head_branch="fix/b",
            head_repo="acme/widgets",
            problem="failed",
            check_name="CI Summary",
            check_status="completed",
            check_conclusion="failure",
            check_url="",
            retriggerable=False,
            action="repair",
        ),
        ci_watchdog.CIProblem(
            pr=12,
            title="C",
            url="u",
            head_sha="fff99990",
            head_branch="fix/c",
            head_repo="acme/widgets",
            problem="cancelled",
            check_name="CI Summary",
            check_status="completed",
            check_conclusion="cancelled",
            check_url="",
            retriggerable=True,
            action="dispatch",
        ),
    ]
    actions = ci_watchdog.retrigger_ci(gh, problems)  # type: ignore[arg-type]
    assert [a.pr for a in actions] == [10, 12]
    assert all(a.ok for a in actions)
    assert gh.calls == [
        ("git/ref/heads/fix/a", "GET", None),
        (RUNS.format("abc12345"), "GET", None),
        ("actions/workflows/ci.yml/dispatches", "POST", {"ref": "fix/a"}),
        ("git/ref/heads/fix/c", "GET", None),
        (RUNS.format("fff99990"), "GET", None),
        ("actions/workflows/ci.yml/dispatches", "POST", {"ref": "fix/c"}),
    ]


def test_retrigger_ci_dry_run_does_not_dispatch() -> None:
    gh = FakeGitHub()
    problems = [
        ci_watchdog.CIProblem(
            pr=10,
            title="A",
            url="u",
            head_sha="abc12345",
            head_branch="fix/a",
            head_repo="acme/widgets",
            problem="missing",
            check_name="CI Summary",
            check_status="",
            check_conclusion="",
            check_url="",
            retriggerable=True,
            action="dispatch",
        )
    ]
    actions = ci_watchdog.retrigger_ci(gh, problems, dry_run=True)  # type: ignore[arg-type]
    assert len(actions) == 1
    assert actions[0].ok is True
    assert "would dispatch" in actions[0].text
    assert gh.calls == []


def test_retrigger_ci_refuses_missing_head_branch() -> None:
    gh = FakeGitHub()
    problems = [
        ci_watchdog.CIProblem(
            pr=10,
            title="A",
            url="u",
            head_sha="abc12345",
            head_branch="",
            head_repo="acme/widgets",
            problem="missing",
            check_name="CI Summary",
            check_status="",
            check_conclusion="",
            check_url="",
            retriggerable=True,
            action="dispatch",
        )
    ]
    actions = ci_watchdog.retrigger_ci(gh, problems)  # type: ignore[arg-type]
    assert len(actions) == 1
    assert actions[0].ok is False
    assert "missing head branch" in actions[0].text
    assert gh.calls == []


def test_parser_accepts_ci_watchdog_flags() -> None:
    arguments = cli.parser().parse_args(
        [
            "factory",
            "ci-watchdog",
            "--retrigger",
            "--dry-run",
            "--stalled-minutes",
            "45",
            "--ghost-minutes",
            "60",
        ]
    )
    assert arguments.factory_command == "ci-watchdog"
    assert arguments.retrigger is True
    assert arguments.dry_run is True
    assert arguments.stalled_minutes == 45
    assert arguments.ghost_minutes == 60


class Out(io.StringIO):
    def isatty(self) -> bool:
        return False


def test_ci_watchdog_command_reports_problems(monkeypatch: pytest.MonkeyPatch) -> None:
    pulls = [
        {
            "number": 10,
            "title": "Fix thing",
            "html_url": "https://github.com/acme/widgets/pull/10",
            "draft": False,
            "labels": [
                {"name": "factory"},
                {"name": "factory:review"},
                {"name": "factory:unowned"},
            ],
            "head": {
                "sha": "abc1234def5678",
                "ref": "fix/a",
                "repo": {"full_name": "acme/widgets"},
            },
        }
    ]
    check_runs: dict[str, Any] = {"check_runs": []}
    queued: dict[str, Any] = {"workflow_runs": []}

    def fake_repo_api(
        self: GitHub, path: str, method: str = "GET", fields: dict[str, Any] | None = None
    ) -> Any:
        if path.startswith("pulls?state=open"):
            return pulls
        if path.startswith("commits/abc1234def5678/check-runs"):
            return check_runs
        if path.startswith("actions/workflows/ci.yml/runs?status=queued"):
            return queued
        raise AssertionError(path)

    monkeypatch.setattr(GitHub, "repo_api", fake_repo_api)
    arguments = cli.parser().parse_args(["factory", "--repo", "acme/widgets", "ci-watchdog"])
    out = Out()
    code = commands.main(arguments, env={"TERM": "xterm"}, stdout=out, stdin=Out(), executable="sh")
    text = out.getvalue()
    assert code == 0
    assert "CI watchdog" in text
    assert "missing" in text
    assert "#10" in text


def test_scan_reviewed_pr_ci_reports_unknown_on_check_run_fetch_exception() -> None:
    """Exception fetching check runs should produce 'unknown' problem, not 'missing'."""

    def raise_on_check_runs(*args: object, **kwargs: object) -> object:
        raise RuntimeError("GitHub API rate limit exceeded")

    # Need to patch check_runs.latest_runs to raise an exception
    import unittest.mock

    with unittest.mock.patch.object(checks, "latest_runs", raise_on_check_runs):
        report = ci_watchdog.scan_reviewed_pr_ci(
            object(),  # type: ignore[arg-type]
            now=NOW,
            stalled_minutes=30,
            ghost_minutes=30,
            pulls=[pr(10, head="head-error", branch="fix/error")],
        )
    assert report.scanned_prs == 1
    assert len(report.prs) == 1
    assert report.prs[0].problem == "unknown"
    assert report.prs[0].retriggerable is False
    assert "inspect CI Summary read failure" in report.prs[0].action


@pytest.mark.parametrize(
    ("head_repo", "head_branch", "tip", "reason"),
    [
        ("fork/widgets", "main", "head", "another repository"),
        ("", "fix/a", "head", "missing head repository"),
        ("acme/widgets", "main", "head", "refusing to dispatch on main"),
        ("acme/widgets", "fix/a", "moved", "no longer matches"),
    ],
)
def test_wrong_dispatch_target_never_posts(
    head_repo: str, head_branch: str, tip: str, reason: str
) -> None:
    gh = FakeGitHub()
    gh.tips[head_branch] = tip
    pull = ci_watchdog._pull_from_raw(
        {
            "number": 7,
            "labels": [{"name": "factory:review"}],
            "head": {"sha": "head", "ref": head_branch, "repo": {"full_name": head_repo}},
        }
    )
    report = ci_watchdog.scan_reviewed_pr_ci(
        gh,  # type: ignore[arg-type]
        now=NOW,
        pulls=[pull],
        runs_for_head={"head": []},
        queued_runs=[],
    )
    row = report.prs[0]
    assert row.head_repo == head_repo
    assert row.retriggerable is (reason == "no longer matches")
    # The mutation boundary must also reject a stale/prebuilt eligible row.
    action = ci_watchdog.retrigger_ci(
        gh,  # type: ignore[arg-type]
        [replace(row, retriggerable=True)],
    )[0]
    assert not action.ok and reason in action.text
    assert all(method == "GET" for _, method, _ in gh.calls)
