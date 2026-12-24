"""Interpretation of scheduler, worker and result signals."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from rotisserie.factory_console.github import JSON, GitHubAuthError, GitHubRateLimitError, _classify
from rotisserie.factory_console.tracker import (
    Result,
    Stage,
    failure_reasons,
    parse_outcome,
    parse_result,
    read_dispatcher,
    read_worker,
)

sys.path.insert(0, str(Path(__file__).resolve().parent))

from console_dispatch_support import (  # type: ignore[import-not-found]
    DISPATCH_DONE,
    job,
    step,
)
from test_factory_console import (  # type: ignore[import-not-found]
    live_catalog,
)

__all__ = ["live_catalog"]


def test_scheduler_states_distinguish_queue_machine_and_selection() -> None:
    assert read_dispatcher({"status": "queued"}, []).stage is Stage.QUEUED
    waiting = read_dispatcher({"status": "in_progress"}, [job("dispatch", [], status="queued")])
    assert waiting.stage is Stage.WAITING_MACHINE
    reading = read_dispatcher(
        {"status": "in_progress"},
        [
            job(
                "dispatch",
                [step("Capture scheduling inventory once", status="in_progress")],
                status="in_progress",
            )
        ],
    )
    assert (reading.stage, reading.text) == (
        Stage.READING_WORK,
        "Reading open issues and pull requests",
    )
    claiming = read_dispatcher(
        {"status": "in_progress"},
        [
            job(
                "dispatch",
                [
                    step("Capture scheduling inventory once"),
                    step(
                        "Advance selected issue or pull request, or pick next work for a model",
                        status="in_progress",
                    ),
                ],
                status="in_progress",
            )
        ],
    )
    assert claiming.stage is Stage.CLAIMING
    assert read_dispatcher({"status": "completed", "conclusion": "success"}, DISPATCH_DONE).finished


def test_worker_assignment_is_not_reported_as_execution() -> None:
    assigned = read_worker({"status": "queued"}, [job("run / factory", [], status="queued")], 3953)
    assert assigned.stage is Stage.ASSIGNED
    choosing = read_worker(
        {"status": "in_progress"},
        [
            job(
                "run / factory",
                [step("Select execution candidate at dispatch time", status="in_progress")],
                status="in_progress",
            )
        ],
    )
    assert choosing.stage is Stage.WORKER_STARTING
    working = read_worker(
        {"status": "in_progress"},
        [
            job(
                "run / factory",
                [step("Run continuous fixed-model factory session", status="in_progress")],
                status="in_progress",
            )
        ],
        7,
    )
    assert (working.stage, working.text) == (Stage.WORKING, "Model is working on #7")
    # Real run 44962194616: candidate selection failed, the session was skipped.
    never = read_worker(
        {"status": "completed", "conclusion": "failure"},
        [
            job(
                "run / factory",
                [
                    step("Select execution candidate at dispatch time", conclusion="failure"),
                    step("Run continuous fixed-model factory session", conclusion="skipped"),
                ],
                conclusion="failure",
            )
        ],
    )
    assert never.finished and never.failed
    assert never.text == "Worker stopped before the model started"


@pytest.mark.parametrize(
    "line",
    [
        'factory log: {"kind":"issue","number":5123,"status":"dispatched",'
        '"worker":"123","model":"hy4","action":"implement"}',
        '{"status":"dispatched","kind":"issue","number":5123,'
        '"worker":"123","model":"hy4","action":"implement"}',
    ],
)
def test_result_parsing_accepts_any_key_order_and_prefix(line: str) -> None:
    result = parse_result(line)
    assert result is not None and result.assignment is not None
    assert (result.assignment.number, result.assignment.worker) == (5123, "123")


def test_result_parsing_deferred_busy_and_malformed() -> None:
    deferred = parse_result(
        'x {"reason":"Every eligible task is claimed","status":"deferred","details":["a"]}'
    )
    assert deferred is not None and (deferred.status, deferred.details) == ("deferred", ["a"])
    busy = parse_result('{"status":"busy","number":3953,"owner_worker":"77"}')
    assert busy is not None and (busy.busy_number, busy.owner_worker) == (3953, "77")
    assert parse_result("irrelevant workflow log {not json") is None
    broken = parse_result('{"status":"dispatched","number":"abc"}')
    assert broken is not None and broken.status == "unknown"


def test_failure_reasons_drop_generic_exit_lines_and_read_tracebacks() -> None:
    notes: list[dict[str, JSON]] = [
        {"annotation_level": "failure", "message": "Process completed with exit code 1."},
        {
            "annotation_level": "failure",
            "message": "Exact requested model could not be selected; no provider fallback",
        },
        {"annotation_level": "warning", "message": "ignored"},
    ]
    assert failure_reasons(notes) == [
        "Exact requested model could not be selected; no provider fallback"
    ]
    log = "Traceback...\nValueError: Unsupported factory provider: bogus\n"
    assert failure_reasons([], log) == ["Unsupported factory provider: bogus"]


def test_failed_outcome_still_links_the_work_pr_with_saved_code() -> None:
    # Verbatim from live run 44968096160 (issue #5592).
    outcome = parse_outcome(
        "[factory-outcome] failed: Code saved on the work PR; validation incomplete; "
        "worker failed: work_failure (work PR: 5660)"
    )
    assert outcome is not None and (outcome.result, outcome.pr) == (Result.FAILED, 5660)


def test_worker_outcome_verdicts() -> None:
    delivered = parse_outcome(
        "t [factory-outcome] code_delivered: Verified PR #5701 was handed off; "
        "agent outcome: success"
    )
    assert delivered is not None and (delivered.result, delivered.pr) == (Result.DELIVERED, 5701)
    idle = parse_outcome(
        "[factory-outcome] idle: No code delivered; worker had no useful work to persist"
    )
    assert idle is not None and idle.result is Result.IDLE


def test_github_errors_are_plain() -> None:
    assert isinstance(
        _classify("gh: To get started with GitHub CLI, please run:  gh auth login"), GitHubAuthError
    )
    assert isinstance(_classify("HTTP 403: API rate limit exceeded for user"), GitHubRateLimitError)
