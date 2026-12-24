"""Run selection, dispatch, execution and failure reporting."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from rotisserie.factory_console import runtime
from rotisserie.factory_console.github import GitHubAuthError, GitHubRateLimitError

sys.path.insert(0, str(Path(__file__).resolve().parent))

from console_dispatch_support import (  # type: ignore[import-not-found]
    dispatched_log,
    job,
    scheduler_routes,
    step,
)
from test_factory_console import (  # type: ignore[import-not-found]
    REPO,
    FakeClock,
    FakeGitHub,
    fake,
    invoke,
    live_catalog,
)

__all__ = ["fake", "live_catalog"]


def test_explicit_selection_forwards_exactly_and_never_prompts(fake: FakeGitHub) -> None:
    code, out = invoke(
        [
            "run",
            "opencode-go",
            "opencode-go/hy4-flash-free",
            "--force",
            "--slot",
            "2",
            "--target",
            "issue:5123",
            "--no-wait",
        ],
        stdin="",
        tty=True,
    )
    assert code == 0
    assert fake.dispatch_inputs() == {
        "provider": "opencode-go",
        "model": "opencode-go/hy4-flash-free",
        "mode": "smoke",
        "action": "advance",
        "force_slot": "true",
        "target": "issue:5123",
        "slot_index": "2",
    }
    assert "Choose" not in out and "Start this?" not in out
    assert "Request sent" in out and "baste watch 900" in out


def test_unforced_next_task_request(fake: FakeGitHub) -> None:
    code, _ = invoke(["run", "nvidia", "auto", "--no-wait"])
    assert code == 0
    inputs = fake.dispatch_inputs()
    assert inputs["force_slot"] == "false" and "target" not in inputs and "slot_index" not in inputs


@pytest.mark.parametrize(
    "argv, message",
    [
        (["run", "not-a-provider", "auto"], "Unknown provider"),
        (["run", "opencode-go", "openrouter/some-model"], "does not belong"),
        (["run"], "Name a provider"),
        (["run", "opencode-go", "auto", "--target", "issue:abc"], "--target must look like"),
    ],
)
def test_invalid_requests_exit_2_without_dispatching(
    fake: FakeGitHub, argv: list[str], message: str
) -> None:
    code, out = invoke(argv)
    assert code == 2 and message in out
    assert not any(call[0] == "workflow" for call in fake.calls)


def test_default_run_stops_once_the_model_actually_started(fake: FakeGitHub) -> None:
    scheduler_routes(fake, log=dispatched_log())
    code, out = invoke(["run", "opencode-go", "opencode-go/hy4-flash-free", "--force"])
    assert code == 0, out
    assert "✓ Claimed issue #3953" in out
    assert "New releases: Fix missing publisher and volume titles" in out
    assert "✓ Assigned to OpenCode Go: opencode-go/hy4-flash-free" in out
    assert "✓ Model started working on #3953" in out
    assert out.index("Assigned to") < out.index("Model started working")
    assert "Refreshing run status" not in out and "JOBS" not in out


def test_assigned_worker_that_never_starts_is_a_failure(fake: FakeGitHub) -> None:
    scheduler_routes(
        fake,
        log=dispatched_log(),
        worker=[
            job(
                "run / factory",
                [
                    step("Select execution candidate at dispatch time", conclusion="failure"),
                    step("Run continuous fixed-model factory session", conclusion="skipped"),
                ],
                conclusion="failure",
                job_id=22,
            ),
        ],
    )
    fake.routes["actions/runs/950$"] = {"id": 950, "status": "completed", "conclusion": "failure"}
    fake.routes["check-runs/22/annotations"] = [
        {
            "annotation_level": "failure",
            "message": "Exact requested model could not be selected; no provider fallback",
        }
    ]
    code, out = invoke(["run", "opencode-go", "opencode-go/hy4-flash-free", "--force"])
    assert code == 4
    assert "Model started working" not in out
    assert "✗ The model never started" in out
    assert "Exact requested model could not be selected" in out


def test_follow_reports_delivered_pr_with_checks_not_as_finished(fake: FakeGitHub) -> None:
    scheduler_routes(
        fake,
        log=dispatched_log(),
        worker=[
            job(
                "run / factory",
                [step("Run continuous fixed-model factory session", at=60)],
                job_id=22,
            ),
            job(
                "Persist trusted worker outcome in the store",
                [step("Classify and persist this completed worker")],
                job_id=23,
            ),
        ],
    )
    fake.routes["actions/runs/950$"] = {
        "id": 950,
        "status": "completed",
        "conclusion": "success",
        "updated_at": "2026-11-21T23:30:00Z",
    }
    fake.texts["actions/jobs/23/logs"] = (
        "[factory-outcome] code_delivered: Verified PR #5701 was handed off; "
        "agent outcome: success\n"
    )
    fake.routes["pr-view"] = {
        "state": "OPEN",
        "reviewDecision": "REVIEW_REQUIRED",
        "title": "Fix titles",
        "url": f"https://github.com/{REPO}/pull/5701",
        "statusCheckRollup": [{"status": "IN_PROGRESS"}, {"conclusion": "SUCCESS"}],
    }
    code, out = invoke(["run", "opencode-go", "auto", "--force", "--follow"])
    assert code == 0, out
    assert "✓ Pull request #5701 delivered" in out
    assert "1 check(s) still running" in out and "Not merged yet" in out


def test_deferred_explains_the_real_reason(fake: FakeGitHub) -> None:
    scheduler_routes(
        fake,
        log=(
            '{"status":"deferred","reason":"Nothing is waiting: every open item is finished, '
            'claimed or blocked.","details":[]}\n'
        ),
    )
    code, out = invoke(["run", "opencode-go", "auto", "--force"])
    assert code == 3
    assert "✗ No work assigned" in out
    assert "Reason: Nothing is waiting" in out
    assert "See why: baste why\n" in out


def test_deferred_target_points_at_why_for_that_issue(fake: FakeGitHub) -> None:
    scheduler_routes(
        fake,
        log=(
            '{"status":"deferred","reason":"Nothing is waiting: every open item is finished, '
            'claimed or blocked.","details":[]}\n'
        ),
    )
    code, out = invoke(["run", "opencode-go", "auto", "--force", "--target", "issue:3953"])
    assert code == 3
    assert "See why: baste why issue:3953" in out


def test_busy_target_offers_take_over_and_cancel(fake: FakeGitHub) -> None:
    scheduler_routes(
        fake, log='{"status":"busy","number":3953,"owner":"factory:77","owner_worker":"77"}\n'
    )
    code, out = invoke(["run", "opencode-go", "auto", "--force", "--target", "issue:3953"])
    assert code == 3
    assert "#3953 is already being worked on" in out
    assert "--take-over" in out and "baste cancel issue:3953" in out


def test_quota_deferred_scheduler_is_explained(fake: FakeGitHub) -> None:
    jobs = [
        job(
            "dispatch",
            [step("Report quota-deferred targeted dispatch without failing a worker")],
            job_id=11,
        )
    ]
    scheduler_routes(fake, log="", jobs=jobs)
    code, out = invoke(["run", "opencode-go", "auto", "--force"])
    assert code == 3 and "API allowance" in out


def test_scheduler_failure_shows_the_error(fake: FakeGitHub) -> None:
    jobs = [
        job(
            "dispatch",
            [step("Advance selected issue or pull request", conclusion="failure")],
            conclusion="failure",
            job_id=11,
        )
    ]
    scheduler_routes(
        fake, log="Traceback\nValueError: Unsupported factory provider: bogus\n", jobs=jobs
    )
    code, out = invoke(["run", "opencode-go", "auto"])
    assert code == 4 and "Unsupported factory provider: bogus" in out


def test_unreadable_decision_is_not_reported_as_success(fake: FakeGitHub) -> None:
    scheduler_routes(fake, log="nothing useful\n")
    code, out = invoke(["run", "opencode-go", "auto"])
    assert code == 6 and "could not be read" in out


def test_github_login_and_rate_limit_errors_exit_5(fake: FakeGitHub) -> None:
    fake.error = GitHubAuthError("GitHub CLI is not logged in. Run: gh auth login")
    code, out = invoke(["run", "opencode-go", "auto"])
    assert code == 5 and "gh auth login" in out
    fake.error = GitHubRateLimitError("GitHub's API limit is used up for now.")
    code, out = invoke(["status"])
    assert code == 5


def test_json_output_is_one_document(fake: FakeGitHub) -> None:
    scheduler_routes(fake, log=dispatched_log())
    code, out = invoke(["run", "opencode-go", "auto", "--force", "--json"])
    document = json.loads(out)
    assert code == 0 == document["exit_code"]
    assert document["result"] == "started"
    assert document["assignment"]["number"] == 3953
    assert document["worker_run_id"] == 950


def test_ctrl_c_stops_watching_without_cancelling(fake: FakeGitHub) -> None:
    scheduler_routes(fake, log=dispatched_log())
    fake.routes["actions/runs/900$"] = {"id": 900, "status": "in_progress"}
    fake.routes["actions/runs/900/jobs"] = {"jobs": [job("dispatch", [], status="queued")]}  # noqa: E501
    clock = FakeClock()

    def interrupt(count: int) -> None:
        if count >= 2:
            raise KeyboardInterrupt

    clock.on_sleep = interrupt
    code, out = invoke(["run", "opencode-go", "auto", "--force"], clock=clock)
    assert code == 130
    assert "Nothing was cancelled" in out and "baste watch 900" in out
    assert not any(call[:2] == ["run", "cancel"] for call in fake.calls)


def test_interactive_menus_choose_provider_model_and_work(fake: FakeGitHub) -> None:
    providers = runtime.providers()
    go = next(index for index, item in enumerate(providers) if item.key == "opencode-go") + 1
    # provider, model (auto), work (next task), force (default yes), confirm.
    answers = f"{go}\n1\n1\n\ny\n"
    code, out = invoke(["run", "--no-wait"], stdin=answers, tty=True)
    assert code == 0, out
    inputs = fake.dispatch_inputs()
    assert (inputs["provider"], inputs["model"], inputs["force_slot"]) == (
        "opencode-go",
        "auto",
        "true",
    )


def test_non_interactive_without_model_uses_auto(fake: FakeGitHub) -> None:
    code, _ = invoke(["run", "opencode-go", "--no-wait"])
    assert code == 0 and fake.dispatch_inputs()["model"] == "auto"
