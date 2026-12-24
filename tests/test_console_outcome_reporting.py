"""Delivery, checks, failures and stale worker outcome reporting."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from rotisserie.factory_console.github import JSON, GitHub, Obj
from rotisserie.factory_console.tracker import Result

sys.path.insert(0, str(Path(__file__).resolve().parent))

from console_dispatch_support import (  # type: ignore[import-not-found]
    DISPATCH_DONE,
    dispatched_log,
    job,
    step,
)
from test_factory_console import (  # type: ignore[import-not-found]
    REPO,
    START,
    WORKER,
    FakeGitHub,
    fake,
    invoke,
    live_catalog,
)

__all__ = ["fake", "live_catalog"]


def test_outcome_goals_follow_the_target_state_not_the_workers_word() -> None:
    from rotisserie.factory_console.service.outcomes import judge
    from rotisserie.factory_console.tracker import WorkerOutcome

    idle = WorkerOutcome(Result.IDLE, "nothing to do")
    conflicted: Obj = {"mergeable": False, "mergeable_state": "dirty", "state": "open"}
    clean: Obj = {"mergeable": True, "mergeable_state": "clean", "state": "open"}
    computing: Obj = {"mergeable": None, "mergeable_state": "unknown", "state": "open"}
    assert judge("merge-conflict", "pr", conflicted, idle)[0] == "not-met"
    assert judge("merge-conflict", "pr", clean, idle)[0] == "met"
    assert judge("merge-conflict", "pr", computing, idle)[0] == "pending"
    stuck: Obj = {"state": "open", "labels": [{"name": "factory:changes-requested"}]}
    moved: Obj = {"state": "open", "labels": [{"name": "factory:review"}]}
    assert judge("review-findings", "pr", stuck, idle) == (
        "not-met",
        "it is still changes-requested",
    )
    assert judge("review-findings", "pr", moved, idle)[0] == "met"
    assert judge("review", "pr", moved, idle)[0] == "not-met"
    assert judge("ci-repair", "pr", {"merged": True}, idle)[0] == "met"
    delivered = WorkerOutcome(Result.DELIVERED, "Verified PR #9 was handed off", 9)
    assert judge("implement", "issue", {}, delivered) == ("met", "pull request #9 was delivered")


def test_latest_misses_ignore_older_requests_and_unstarted_ones() -> None:
    from rotisserie.factory_console.service.outcomes import RequestOutcome, latest_misses

    def outcome(run: int, target: str, goal: str) -> RequestOutcome:
        return RequestOutcome(
            run, START, target, "dispatched", "", "review", "m", "w", None, "", "", goal, ""
        )

    found = [
        outcome(4, "pr:1", "not-started"),  # deferred: does not hide the real result
        outcome(3, "pr:1", "met"),
        outcome(2, "pr:1", "not-met"),  # older miss, since fixed
        outcome(1, "pr:2", "not-met"),
    ]
    assert [item.scheduler_run for item in latest_misses(found)] == [1]


def test_outcomes_flags_an_idle_worker_that_left_conflicts(fake: FakeGitHub) -> None:
    fake.routes["fixed-model-factory-dispatch.yml/runs"] = {
        "workflow_runs": [
            {
                "id": 900,
                "display_title": "Factory dispatch · pr:3953",
                "status": "completed",
                "created_at": "2026-11-21T22:30:00Z",
            },
            {"id": 901, "display_title": "Factory dispatch · opencode-go", "status": "completed"},
        ]
    }
    fake.routes["actions/runs/900/jobs"] = {"jobs": list[JSON](DISPATCH_DONE)}
    fake.texts["actions/jobs/11/logs"] = dispatched_log(
        kind="pr", number=3953, action="merge-conflict", dispatched_at=int(START.timestamp())
    )
    fake.routes["free-model-factory-entry.yml/runs"] = {
        "workflow_runs": [
            {
                "id": 950,
                "display_title": (
                    f"Factory {WORKER} · opencode-go/hy4-flash-free · fixed-model entry"
                ),
                "created_at": "2026-11-21T23:00:31Z",
            }
        ]
    }
    fake.routes["actions/runs/950$"] = {"id": 950, "status": "completed"}
    fake.routes["actions/runs/950/jobs"] = {
        "jobs": [job("Persist trusted worker outcome in the store", [step("Classify")], job_id=31)]
    }
    fake.texts["actions/jobs/31/logs"] = "[factory-outcome] idle: The model found nothing to do\n"
    fake.routes["pulls/3953$"] = {"mergeable": False, "mergeable_state": "dirty", "state": "open"}
    code, out = invoke(["outcomes", "--since", "2h"])
    assert code == 0
    assert "Requests since" in out and "(1)" in out  # the routine pass is left out
    assert "pr:3953: it still has merge conflicts" in out
    assert "the worker reported nothing to do, but the goal does not hold" in out
    code, out = invoke(["--json", "outcomes", "--all"])
    data = json.loads(out)
    assert data["goals"]["not-met"] == 1
    assert data["requests"][0]["worker_result"] == "idle"


def test_report_and_status_count_a_worker_on_an_issue_and_its_pr_once(fake: FakeGitHub) -> None:
    fake.routes[r"issues\?state=open&per_page=100&page=1&"] = [
        {"number": 11, "title": "The issue", "labels": [{"name": f"factory:{WORKER}"}]},
        {
            "number": 12,
            "title": "Its pull request",
            "pull_request": {},
            "labels": [{"name": f"factory:{WORKER}"}],
        },
    ]
    code, out = invoke(["--json", "status"])
    assert code == 0
    code, report = invoke(["report", "--since", "1h"])
    assert "1 item(s) being worked on now" in report
    code, out = invoke(["status"])
    assert "Working now (1)" in out


def test_routine_scheduler_passes_list_every_worker_they_started() -> None:
    from rotisserie.factory_console.service.outcomes import routine_assignments

    log = (
        '2026-11-22T04:09:01Z Factory 1236998703300 assignment: {"kind": "pr", "number": 5662, '
        '"worker": "1236998703300", "stage": "factory:review"}\n'
        "2026-11-22T04:09:02Z Starting Factory 1236998703300 (dispatch attempt 1/3)\n"
        '2026-11-22T04:09:03Z Factory 1078053396700 assignment: {"kind": "issue", "number": 3483, '
        '"worker": "1078053396700", "stage": "factory:building"}\n'
        '    echo "Factory ${worker} assignment: ${assignment}"\n'
    )
    found = routine_assignments(log, START)
    assert [(item.kind, item.number, item.worker, item.action) for item in found] == [
        ("pr", 5662, "1236998703300", "review"),
        ("issue", 3483, "1078053396700", "implement"),
    ]


def test_outcomes_counts_a_closed_pr_as_overtaken_not_missed(fake: FakeGitHub) -> None:
    fake.routes["fixed-model-factory-dispatch.yml/runs"] = {
        "workflow_runs": [
            {
                "id": 900,
                "display_title": "Factory dispatch · pr:3953",
                "status": "completed",
                "created_at": "2026-11-21T22:30:00Z",
            }
        ]
    }
    fake.routes["actions/runs/900/jobs"] = {"jobs": list[JSON](DISPATCH_DONE)}
    fake.texts["actions/jobs/11/logs"] = dispatched_log(
        kind="pr", number=3953, action="review", dispatched_at=int(START.timestamp())
    )
    fake.routes["free-model-factory-entry.yml/runs"] = {
        "workflow_runs": [{"id": 950, "display_title": f"Factory {WORKER} · fixed-model entry"}]
    }
    fake.routes["actions/runs/950$"] = {"id": 950, "status": "completed"}
    fake.routes["actions/runs/950/jobs"] = {
        "jobs": [job("Persist trusted worker outcome in the store", [step("Classify")], job_id=31)]
    }
    fake.texts["actions/jobs/31/logs"] = (
        "[factory-outcome] failed: Assignment target is no longer owned\n"
    )
    fake.routes["pulls/3953$"] = {"state": "closed", "merged": False}
    code, out = invoke(["--json", "outcomes"])
    data = json.loads(out)
    assert data["requests"][0]["goal"] == "closed"
    code, out = invoke(["outcomes"])
    assert "Not done" not in out


def test_check_logs_are_summarized_by_their_first_real_failure() -> None:
    from rotisserie.factory_console.service.checks import summarize_log

    fmt = (
        "2026-11-20T17:20:00Z Diff in /home/runner/work/widgets/widgets/"
        "native/roll-service/src/a.rs:162:\n"
        "2026-11-20T17:20:00Z Diff in /home/runner/work/widgets/widgets/"
        "native/roll-service/src/b.rs:9:\n"
        "##[error]Process completed with exit code 1.\n"
    )
    kind, summary, files = summarize_log(fmt)
    assert kind == "formatting"
    assert summary == "cargo fmt --check wants changes in a.rs, b.rs"
    assert files == ("native/roll-service/src/a.rs", "native/roll-service/src/b.rs")
    tests = (
        "test same_path_openapi::tests::checked_in_contract_is_current ... FAILED\n"
        "error: test failed, to rerun pass `-p widgets-roll-service --lib`\n"
    )
    kind, summary, _ = summarize_log(tests)
    assert kind == "tests"
    assert "same_path_openapi::tests::checked_in_contract_is_current" in summary
    assert "regenerate it" in summary
    kind, summary, _ = summarize_log("error[E0308]: mismatched types\n")
    assert (kind, summary) == ("compile", "error[E0308]: mismatched types")
    kind, summary, _ = summarize_log("##[error]Process completed with exit code 1.\n")
    assert kind == "other"


def test_checks_command_reports_failing_checks_on_the_head(fake: FakeGitHub) -> None:
    fake.routes[r"pulls/5629$"] = {"head": {"sha": "6dcf97e6" + "0" * 32}}
    fake.routes[r"commits/6dcf97e6\w+/check-runs"] = {
        "check_runs": [
            {"id": 71, "name": "rust-roll", "conclusion": "failure", "html_url": "u1"},
            {"id": 72, "name": "lint", "conclusion": "success", "html_url": "u2"},
        ]
    }
    fake.texts["actions/jobs/71/logs"] = "Diff in /home/runner/work/w/w/src/a.rs:1:\n"
    code, out = invoke(["checks", "pr:5629"])
    assert code == 0
    assert "rust-roll (formatting): cargo fmt --check wants changes in a.rs" in out
    assert "--action ci-repair" in out and "lint" not in out


def test_by_item_flags_items_going_in_circles() -> None:
    from rotisserie.factory_console.service.outcomes import RequestOutcome, by_item

    def outcome(run: int, target: str, goal: str, result: str = "failed") -> RequestOutcome:
        return RequestOutcome(
            run, START, target, "dispatched", "", "review-findings", "m", "w", None,
            result, "", goal, "",
        )  # fmt: skip

    histories = by_item(
        [
            outcome(5, "pr:1", "pending", "running"),
            outcome(4, "pr:1", "not-met"),
            outcome(3, "pr:1", "not-met"),
            outcome(2, "pr:2", "met", "delivered"),
            outcome(1, "pr:2", "not-met"),
        ]
    )
    assert [(item.target, item.rounds, item.missed, item.churning) for item in histories] == [
        ("pr:1", 3, 2, True),
        ("pr:2", 2, 1, False),
    ]


def test_outcomes_names_the_factory_gate_that_rejected_a_change(fake: FakeGitHub) -> None:
    from rotisserie.factory_console.service.outcomes import validation_failure
    from rotisserie.factory_console.tracker import Tracker

    fake.texts["actions/jobs/41/logs"] = (
        "x factory fast checks failed: native ingress/deployment/write guard tests "
        "(log: /tmp/factory-fast-checks-1.log)\n"
    )
    jobs: list[Obj] = [job("run / factory", [], job_id=41)]
    tracker = Tracker(GitHub(REPO, executable="sh"))
    assert validation_failure(tracker, jobs) == (
        "factory fast checks failed: native ingress/deployment/write guard tests"
    )
    assert validation_failure(tracker, [job("other", [], job_id=42)]) == ""


def test_a_ci_repair_goal_is_green_checks_not_a_stage_label(fake: FakeGitHub) -> None:
    fake.routes["fixed-model-factory-dispatch.yml/runs"] = {
        "workflow_runs": [
            {
                "id": 900,
                "display_title": "Factory dispatch · pr:3953",
                "status": "completed",
                "created_at": "2026-11-21T22:30:00Z",
            }
        ]
    }
    fake.routes["actions/runs/900/jobs"] = {"jobs": list[JSON](DISPATCH_DONE)}
    fake.texts["actions/jobs/11/logs"] = dispatched_log(
        kind="pr", number=3953, action="ci-repair", dispatched_at=int(START.timestamp())
    )
    fake.routes["free-model-factory-entry.yml/runs"] = {
        "workflow_runs": [{"id": 950, "display_title": f"Factory {WORKER} · fixed-model entry"}]
    }
    fake.routes["actions/runs/950$"] = {"id": 950, "status": "completed"}
    fake.routes["actions/runs/950/jobs"] = {
        "jobs": [job("Persist trusted worker outcome in the store", [step("Classify")], job_id=31)]
    }
    fake.texts["actions/jobs/31/logs"] = "[factory-outcome] work_completed: Repaired\n"
    fake.routes["pulls/3953$"] = {
        "state": "open",
        "labels": [{"name": "factory:review"}],
        "head": {"sha": "b" * 40},
    }
    fake.routes[r"commits/b{40}/check-runs"] = {
        "check_runs": [{"id": 5, "name": "rust-roll", "conclusion": "failure", "html_url": "u"}]
    }
    code, out = invoke(["--json", "outcomes"])
    request = json.loads(out)["requests"][0]
    assert request["goal"] == "not-met"
    assert request["goal_text"] == "its checks still fail: rust-roll"


def test_outcomes_shows_the_first_error_from_the_published_excerpt(fake: FakeGitHub) -> None:
    from rotisserie.factory_console.service.outcomes import validation_failure
    from rotisserie.factory_console.tracker import Tracker

    fake.texts["actions/jobs/41/logs"] = (
        "x factory fast checks failed: frontend typecheck (log: /tmp/f.log)\n"
        "=== factory fast check failure output ===\n"
        "### frontend typecheck\n"
        "src/api.ts(3,1): error TS2322: Type 'string' is not assignable to type 'number'.\n"
        "[exit 2]\n"
        "=== end factory fast check failure output ===\n"
    )
    tracker = Tracker(GitHub(REPO, executable="sh"))
    assert validation_failure(tracker, [job("run / factory", [], job_id=41)]) == (
        "factory fast checks failed: frontend typecheck "
        "(src/api.ts(3,1): error TS2322: Type 'string' is not assignable to type 'number'.)"
    )


def conflict_routes(fake: FakeGitHub) -> None:
    fake.routes[r"pulls/5660$"] = {"head": {"ref": "feature"}, "base": {"ref": "main"}}
    fake.routes[r"compare/main\.\.\.feature"] = {
        "merge_base_commit": {"sha": "base1"},
        "behind_by": 14,
    }
    fake.routes[r"pulls/5660/files"] = [
        {"filename": "src/shared.rs", "status": "modified"},
        {"filename": "src/untouched.rs", "status": "modified"},
        {"filename": "src/new.rs", "status": "added"},
    ]
    fake.routes[r"contents/src/shared\.rs\?ref=base1"] = {"sha": "old"}
    fake.routes[r"contents/src/shared\.rs\?ref=main"] = {"sha": "new"}
    fake.routes[r"contents/src/untouched\.rs\?ref="] = {"sha": "same"}
    fake.routes[r"commits\?path=src/shared\.rs"] = [
        {"sha": "6dcf97e6aa", "commit": {"message": "checkpoint(factory): issue #5624"}}
    ]
    fake.routes[r"commits/6dcf97e6aa/pulls"] = [{"number": 5629, "merged_at": "2026-11-22"}]


def test_conflicts_names_files_main_also_changed_and_the_merged_pr(fake: FakeGitHub) -> None:
    conflict_routes(fake)
    code, out = invoke(["--json", "conflicts", "pr:5660"])
    data = json.loads(out)
    assert code == 0
    assert data["checked"] == 2  # added files cannot conflict
    assert [item["path"] for item in data["overlaps"]] == ["src/shared.rs"]
    assert data["prs"] == [5629]
    assert data["text"] == "PR #5660: main also changed shared.rs (in #5629)"
