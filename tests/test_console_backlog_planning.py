"""Backlog planning, model selection and unstick dispatch."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from rotisserie.factory_console.github import JSON, GitHub, GitHubNotFoundError

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_factory_console import (  # type: ignore[import-not-found]
    FULL_BACKLOG,
    LIVE_MODELS,
    REPO,
    START,
    FakeGitHub,
    fake,
    invoke,
    live_catalog,
    open_issue,
    unstick_routes,
)

__all__ = ["fake", "live_catalog"]


def test_unstick_plans_backlog_work_with_the_best_set_up_model(fake: FakeGitHub) -> None:
    unstick_routes(fake, FULL_BACKLOG)
    code, out = invoke(["--json", "unstick", "--dry-run"])
    data = json.loads(out)
    plan = data["plan"]
    assert code == 0
    assert plan["needed_to_reopen_intake"] == 2  # 7 in the backlog, limit 6
    work = [(item["task"]["target"], item["task"]["action"]) for item in plan["assignments"]]
    # Reviews first (they can leave the backlog directly), then repairs, then conflicts.
    assert work == [
        ("pr:301", "review"),
        ("pr:306", "review"),
        ("pr:307", "review"),
        ("pr:302", "ci-repair"),
        ("pr:303", "review-findings"),
        ("pr:304", "merge-conflict"),
    ]
    assert {item["model"] for item in plan["assignments"]} == {
        "opencode-go/nemotron-3.5-lightning-free"
    }
    assert "5 of 10 runs delivered" in plan["model_choice"]
    assert [reason["prs"] for reason in plan["held"]] == [[305]]
    assert not any(call[0] == "workflow" for call in fake.calls)


def test_unstick_starts_one_forced_targeted_worker_per_task(fake: FakeGitHub) -> None:
    unstick_routes(fake, FULL_BACKLOG)
    code, out = invoke(["unstick", "--max", "2", "--yes"])
    assert code == 0
    assert "Plan: 2 workers" in out
    assert "4 more could be started (raise --max)" in out
    sent = [
        dict(call[i + 1].split("=", 1) for i, item in enumerate(call) if item == "-f")
        for call in fake.calls
        if call[0] == "workflow"
    ]
    assert [(item["target"], item["action"], item["force_slot"]) for item in sent] == [
        ("pr:301", "review", "true"),
        ("pr:306", "review", "true"),
    ]
    assert all(item["provider"] == "opencode-go" for item in sent)
    assert "pr:301: request sent" in out


def test_unstick_needs_confirmation_outside_a_terminal(fake: FakeGitHub) -> None:
    unstick_routes(fake, FULL_BACKLOG)
    code, out = invoke(["unstick"])
    assert code == 3
    assert "Add --yes to start these workers." in out
    assert not any(call[0] == "workflow" for call in fake.calls)


def test_unstick_asks_before_starting_in_a_terminal(fake: FakeGitHub) -> None:
    unstick_routes(fake, FULL_BACKLOG)
    code, out = invoke(["unstick"], stdin="n\n", tty=True)
    assert code == 3
    assert "Nothing was started." in out
    assert not any(call[0] == "workflow" for call in fake.calls)


def test_unstick_without_backpressure_starts_issues_that_can_start(fake: FakeGitHub) -> None:
    unstick_routes(fake, [], issues=[open_issue(41, "factory:unowned"), open_issue(42, "epic")])
    code, out = invoke(["--json", "unstick", "--dry-run"])
    plan = json.loads(out)["plan"]
    assert [item["task"]["target"] for item in plan["assignments"]] == ["issue:41"]
    assert plan["assignments"][0]["task"]["action"] == "advance"
    assert plan["diagnosis"][0]["code"] == "ready"


def test_unstick_honors_an_explicit_provider_and_model(fake: FakeGitHub) -> None:
    unstick_routes(fake, FULL_BACKLOG)
    code, out = invoke(
        ["--json", "unstick", "opencode-go", "opencode-go/hy4-flash-free", "--dry-run"]
    )
    plan = json.loads(out)["plan"]
    assert {item["model"] for item in plan["assignments"]} == {"opencode-go/hy4-flash-free"}
    assert plan["model_choice"] == "you chose it"


def test_unstick_reports_when_no_model_has_a_track_record(fake: FakeGitHub) -> None:
    unstick_routes(fake, FULL_BACKLOG)
    fake.routes["secret-list"] = []
    code, out = invoke(["unstick", "--dry-run"])
    assert code == 3
    assert "No set-up, unpaused model that the provider still offers has a track record" in out


def test_unstick_skips_models_the_provider_no_longer_offers(fake: FakeGitHub) -> None:
    unstick_routes(fake, FULL_BACKLOG)
    # nemotron has the best record but OpenCode Go no longer lists it; the worker
    # would refuse it ("not a current zero-price tool-capable Go model").
    LIVE_MODELS["opencode-go"] = frozenset({"opencode-go/hy4-flash-free"})
    code, out = invoke(["--json", "unstick", "--dry-run"])
    plan = json.loads(out)["plan"]
    assert {item["model"] for item in plan["assignments"]} == {"opencode-go/hy4-flash-free"}
    assert "could not check" not in plan["model_choice"]


def test_unstick_ranks_unverifiable_models_after_checked_ones(fake: FakeGitHub) -> None:
    unstick_routes(fake, FULL_BACKLOG)
    LIVE_MODELS["opencode-go"] = None  # no readable live list on this machine
    code, out = invoke(["--json", "unstick", "--dry-run"])
    plan = json.loads(out)["plan"]
    assert "could not check that the provider still offers it" in plan["model_choice"]


def _missing() -> JSON:
    raise GitHubNotFoundError("gone")


def test_a_pr_whose_files_main_deleted_is_probably_obsolete(fake: FakeGitHub) -> None:
    from rotisserie.factory_console.service.obsolete import pr_staleness

    fake.routes[r"pulls/304/files"] = [
        {"filename": "tests/test_factory_state_cache.py", "status": "modified"},
        {"filename": "app/kept.py", "status": "modified"},
        {"filename": "app/new.py", "status": "added"},  # added files are not checked
        {"filename": "docs/gone.md", "status": "modified"},
    ]
    fake.routes[r"contents/tests/test_factory_state_cache.py"] = _missing
    fake.routes[r"contents/docs/gone.md"] = _missing
    fake.routes[r"contents/app/kept.py"] = {"sha": "x"}
    fake.routes[r"commits\?path=tests/test_factory_state_cache.py"] = [
        {"sha": "11627036aa", "commit": {"message": "chore(factory): move it (#5531)\n\nbody"}}
    ]
    found = pr_staleness(GitHub(REPO, executable="sh"), 304)
    assert found.checked == 3
    assert found.deleted == ("tests/test_factory_state_cache.py", "docs/gone.md")
    assert found.obsolete
    assert "main deleted 2 of the 3 files" in found.text
    assert "removed by 11627036 chore(factory): move it (#5531)" in found.text


def test_unstick_sends_no_worker_to_an_obsolete_pr(fake: FakeGitHub) -> None:
    unstick_routes(fake, FULL_BACKLOG)
    fake.routes[r"pulls/304/files"] = [{"filename": "gone.py", "status": "modified"}]
    fake.routes[r"contents/gone.py"] = _missing
    code, out = invoke(["--json", "unstick", "--dry-run"])
    plan = json.loads(out)["plan"]
    targets = [item["task"]["target"] for item in plan["assignments"]]
    assert "pr:304" not in targets and "pr:301" in targets
    assert [reason["prs"] for reason in plan["obsolete"]] == [[304]]
    code, out = invoke(["unstick", "--dry-run"])
    assert "Needs you: probably obsolete (1)" in out


def test_close_closes_the_pr_and_its_issue_as_not_planned(fake: FakeGitHub) -> None:
    fake.routes[r"issues/5575$"] = {"number": 5575, "title": "SQL budgets", "labels": []}
    fake.routes[r"pulls/5575$"] = {
        "title": "Rust API: SQL budgets",
        "body": "Closes #4737.",
        "head": {"ref": "factory/work-checkpoints/issue-4737/beam-free/1"},
        "state": "open",
        "labels": [],
    }
    fake.routes[r"issues/4737$"] = {"number": 4737, "state": "open"}
    code, out = invoke(["close", "pr:5575", "--reason", "Retired in #5239."])
    assert code == 3 and "Nothing was closed. Add --yes" in out
    assert not any(call[:2] == ["pr", "close"] for call in fake.calls)
    code, out = invoke(["close", "pr:5575", "--reason", "Retired in #5239.", "--yes"])
    assert code == 0
    assert "Closed PR #5575 and issue #4737" in out
    pr_close = next(call for call in fake.calls if call[:2] == ["pr", "close"])
    assert pr_close[pr_close.index("--comment") + 1] == "Retired in #5239."
    issue_close = next(call for call in fake.calls if call[:2] == ["issue", "close"])
    assert issue_close[2] == "4737"
    assert issue_close[issue_close.index("--reason") + 1] == "not planned"


def test_close_refuses_issues_and_an_empty_reason(fake: FakeGitHub) -> None:
    code, out = invoke(["close", "issue:5", "--reason", "x", "--yes"])
    assert code == 2 and "close takes pull requests" in out


def test_unstick_starts_no_more_issues_than_the_limits_leave_room_for(fake: FakeGitHub) -> None:
    issues = [open_issue(n, "factory:unowned") for n in range(41, 51)]
    # 4 PRs in the backlog (limit 6): room for 2 more.
    unstick_routes(fake, FULL_BACKLOG[:4], issues=issues)
    code, out = invoke(["--json", "unstick", "--dry-run"])
    plan = json.loads(out)["plan"]
    issue_tasks = [
        item["task"]["target"]
        for item in plan["assignments"]
        if item["task"]["target"].startswith("issue:")
    ]
    assert issue_tasks == ["issue:41", "issue:42"]
    assert "adds at most 2" in plan["diagnosis"][0]["text"]


def test_unstick_sends_ci_repair_not_review_when_checks_are_red(fake: FakeGitHub) -> None:
    unstick_routes(fake, FULL_BACKLOG)
    fake.routes[r"pulls/303$"] = {"head": {"sha": "a" * 40}}
    fake.routes[r"commits/a{40}/check-runs"] = {
        "check_runs": [{"id": 81, "name": "rust-roll", "conclusion": "failure", "html_url": "u"}]
    }
    fake.texts["actions/jobs/81/logs"] = "test x::y ... FAILED\n"
    code, out = invoke(["--json", "unstick", "--dry-run"])
    plan = json.loads(out)["plan"]
    work = {item["task"]["target"]: item["task"] for item in plan["assignments"]}
    assert work["pr:303"]["action"] == "ci-repair"  # was changes-requested
    assert "checks fail: rust-roll: failing tests: x::y" in work["pr:303"]["why"]


def test_unstick_skip_and_only_scope_the_plan(fake: FakeGitHub) -> None:
    unstick_routes(fake, FULL_BACKLOG)
    code, out = invoke(["--json", "unstick", "--dry-run", "--skip", "pr:301", "--skip", "pr:306"])
    targets = [item["task"]["target"] for item in json.loads(out)["plan"]["assignments"]]
    assert "pr:301" not in targets and "pr:306" not in targets and "pr:307" in targets
    code, out = invoke(["--json", "unstick", "--dry-run", "--only", "pr:302"])
    targets = [item["task"]["target"] for item in json.loads(out)["plan"]["assignments"]]
    assert targets == ["pr:302"]
    code, out = invoke(["unstick", "--dry-run", "--skip", "5656"])
    assert code == 2 and "--skip/--only take pr:N or issue:N" in out


def test_unstick_hands_repeated_conflict_failures_to_a_person(fake: FakeGitHub) -> None:
    from rotisserie.factory_console.service import outcomes

    unstick_routes(fake, FULL_BACKLOG)

    def missed(_github: GitHub, *, since: object, **_: object) -> list[object]:
        return [
            outcomes.RequestOutcome(
                n,
                START,
                "pr:304",
                "dispatched",
                "",
                "merge-conflict",
                model,
                "w",
                n,
                "failed",
                "",
                "not-met",
                "",
            )  # fmt: skip
            for n, model in enumerate(["a/x", "b/y", "opencode-go/hy4-flash-free"])
        ]

    import pytest as _pytest

    with _pytest.MonkeyPatch.context() as patch:
        patch.setattr(outcomes, "request_outcomes", missed)
        code, out = invoke(["--json", "unstick", "--dry-run"])
    plan = json.loads(out)["plan"]
    assert "pr:304" not in [item["task"]["target"] for item in plan["assignments"]]
    assert plan["needs_person"][0]["prs"] == [304]
    assert "3 models failed to resolve its conflicts" in plan["needs_person"][0]["text"]
