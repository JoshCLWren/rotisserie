"""Regression for #5000: roster cadence must never sleep in the dispatch job.

Delays belong to a separate timer workflow with no lease permission and no
dispatcher lane group. The dispatcher job itself is lane-grouped (run-unique
for roster passes) and lease safety lives in the store claim batch, so the
successor can never claim work and never blocks a dispatch lane while waiting.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

from tests.workflow_files import adopter_view, own_steps, resolved_group


WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"
DISPATCHER_PATH = WORKFLOWS / "fixed-model-factory-dispatch.yml"
SUCCESSOR_PATH = WORKFLOWS / "fixed-model-factory-roster-successor.yml"
OLD_GLOBAL_GROUP = "fixed-model-factory-dispatch"


def load_workflow(path: Path) -> dict:
    return yaml.safe_load(adopter_view(path.name))


def timer_step() -> dict:
    return load_workflow(SUCCESSOR_PATH)["jobs"]["wait_and_wake"]["steps"][0]


def test_dispatcher_releases_both_locks_before_roster_delay() -> None:
    dispatcher = load_workflow(DISPATCHER_PATH)
    job = dispatcher["jobs"]["dispatch"]
    # Roster passes are run-unique: two passes never share a job group, so
    # their read phases overlap and only the store claim batches serialize.
    first = resolved_group(job["concurrency"]["group"], {"mode": "roster"}, github={"run_id": "111"})
    second = resolved_group(job["concurrency"]["group"], {"mode": "roster"}, github={"run_id": "222"})
    assert first.startswith("fixed-model-factory-dispatch-run-")
    assert first != second != OLD_GLOBAL_GROUP

    steps = own_steps(job)
    cadence = next(
        step for step in steps
        if step.get("name") == "Queue roster successor outside assignment lease lock"
    )
    script = cadence["run"]

    # Waiting in this job would delay its lane and the caller's ingress lane;
    # the timer workflow owns every delay and cannot claim work.
    assert re.search(r"(?m)^\s*sleep\s+", script) is None
    assert "gh workflow run fixed-model-factory-dispatch.yml" not in script
    assert script.count("gh workflow run fixed-model-factory-roster-successor.yml") == 2
    assert 'delay_seconds=240' in script
    assert '"delay_seconds=$delay_seconds"' in script

    # Keep the quota/reset bounds for both deferred and unreadable budgets.
    # A bounded session chains through a trustworthy zero even with a proven
    # empty backlog (issue #519); a legacy caller with no tick budget keeps
    # its prior behavior. Zero-with-backlog (or an unreadable snapshot) always
    # defers to the timer.
    assert 'BUDGET_UNREADABLE:-' in script
    assert 'QUOTA_DEFERRED:-' in script
    assert 'BUDGET_DEFERRED:-' in script
    assert 'dispatched_count" == "0" && "$dispatch_failed" == "false" && "$backlog_count" == "0"' in script
    assert "factory-discovery.json" in script
    assert 'reset_epoch - now_epoch + 15' in script
    assert 'delay_seconds > 3700' in script
    assert "steps.api_budget.outputs.quota_deferred == 'true'" in cadence["if"]
    assert "inputs.mode == 'roster'" in cadence["if"]
    assert "!(inputs.target || inputs.provider)" in cadence["if"]

    # Scheduler is at the end, after every assignment and review operation;
    # only the store token removal follows it.
    assert cadence is steps[-2]
    assert steps[-1]["name"] == "Remove the factory store token"


def test_a_completion_pass_restarts_a_broken_roster_chain_only_when_none_waits() -> None:
    """Completion passes replaced the pending roster passes on Nov 26 and the chain died."""
    job = load_workflow(DISPATCHER_PATH)["jobs"]["dispatch"]
    cadence = next(
        step for step in own_steps(job)
        if step.get("name") == "Queue roster successor outside assignment lease lock"
    )
    assert "inputs.source_run_id != ''" in cadence["if"]
    script = cadence["run"]
    guard = script.index('if [[ -n "${COMPLETION_SOURCE:-}" ]]')
    assert guard < script.index("chain_roster_successor()")
    assert "fixed-model-factory-roster-successor.yml/runs" in script
    assert 'display_title == "Factory dispatch · roster"' in script
    assert cadence["env"]["COMPLETION_SOURCE"] == "${{ inputs.source_run_id }}"


def test_successor_is_isolated_and_read_only_except_actions_dispatch() -> None:
    workflow = load_workflow(SUCCESSOR_PATH)
    job = workflow["jobs"]["wait_and_wake"]
    triggers = workflow.get("on", workflow.get(True, {}))

    assert set(triggers) == {"workflow_dispatch"}
    assert set(workflow["permissions"]) == {"actions", "contents"}
    assert workflow["permissions"] == {"actions": "write", "contents": "read"}
    assert job["permissions"] == {"actions": "write", "contents": "read"}
    assert "concurrency" not in job

    # Coalesce duplicate timers independently of every dispatcher lane,
    # never cancel an active timer.
    assert workflow["concurrency"]["group"] == "fixed-model-factory-roster-successor"
    assert workflow["concurrency"]["queue"] == "single"
    assert workflow["concurrency"]["cancel-in-progress"] is False
    assert workflow["concurrency"]["group"] != OLD_GLOBAL_GROUP
    assert job["timeout-minutes"] >= 63

    script = timer_step()["run"]
    assert re.search(r"(?m)^\s*sleep\s+", script)
    assert script.count("gh workflow run fixed-model-factory-dispatch.yml") == 1
    assert "--ref main -f mode=roster" in script
    assert "gh api" not in script
    assert "gh issue" not in script
    assert "gh pr" not in script


def _run_timer(tmp_path: Path, delay: str) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """Execute the actual successor shell body using no-network stub commands."""
    trace = tmp_path / "calls"
    for name in ("sleep", "gh"):
        executable = tmp_path / name
        executable.write_text(
            "#!/bin/sh\nprintf '%s %s\\n' '" + name + "' \"$*\" >> \"$TRACE\"\n",
            encoding="utf-8",
        )
        executable.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ.get('PATH', '')}",
        "TRACE": str(trace),
        "DELAY_SECONDS": delay,
        "GITHUB_REPOSITORY": "acme/widgets",
    }
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", timer_step()["run"]],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=5,
    )
    calls = trace.read_text(encoding="utf-8").splitlines() if trace.exists() else []
    return result, calls


@pytest.mark.parametrize("delay", ["15", "240", "3700"])
def test_successor_waits_and_dispatches_one_roster_cycle(tmp_path: Path, delay: str) -> None:
    result, calls = _run_timer(tmp_path, delay)
    assert result.returncode == 0, result.stderr
    assert calls == [
        f"sleep {delay}",
        "gh workflow run fixed-model-factory-dispatch.yml "
        "--repo acme/widgets --ref main -f mode=roster",
    ]


@pytest.mark.parametrize("delay", ["", "0", "-1", "14", "3701", "abc", "2.5"])
def test_successor_rejects_invalid_delays_without_dispatch(tmp_path: Path, delay: str) -> None:
    result, calls = _run_timer(tmp_path, delay)
    assert result.returncode != 0
    assert calls == []


def _run_chain(
    tmp_path: Path, discovery: str | None, **outputs: str
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """Execute the actual dispatcher chain step with a stubbed ``gh``."""
    import time

    steps = own_steps(load_workflow(DISPATCHER_PATH)["jobs"]["dispatch"])
    script = next(
        step["run"] for step in steps
        if step.get("name") == "Queue roster successor outside assignment lease lock"
    )
    runner_temp = tmp_path / "runner"
    runner_temp.mkdir()
    if discovery is not None:
        (runner_temp / "factory-discovery.json").write_text(discovery, encoding="utf-8")
    trace = tmp_path / "calls"
    gh = tmp_path / "gh"
    gh.write_text(f"#!/bin/sh\nprintf '%s %s\\n' gh \"$*\" >> \"$TRACE\"\n", encoding="utf-8")
    gh.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ.get('PATH', '')}",
        "TRACE": str(trace),
        "RUNNER_TEMP": str(runner_temp),
        "GITHUB_REPOSITORY": "acme/widgets",
        "GITHUB_OUTPUT": str(tmp_path / "output"),
        "DISPATCHED_COUNT": "0",
        "DISPATCH_FAILED": "false",
        "UNAVAILABLE_COUNT": "0",
        "BUDGET_DEFERRED": "false",
        "BUDGET_UNREADABLE": "false",
        "QUOTA_DEFERRED": "",
        "API_RESET_EPOCH": str(int(time.time()) + 120),
        "COMPLETION_SOURCE": "",
        **outputs,
    }
    result = subprocess.run(
        ["bash", "-c", script], env=env, capture_output=True, text=True, check=False, timeout=10
    )
    calls = trace.read_text(encoding="utf-8").splitlines() if trace.exists() else []
    return result, calls


def test_zero_work_with_nonempty_backlog_schedules_successor(tmp_path: Path) -> None:
    result, calls = _run_chain(tmp_path, '{"issues": [{"number": 7}], "prs": []}')
    assert result.returncode == 0, result.stderr
    assert "discovery backlog is 1" in result.stdout
    assert calls == [
        "gh workflow run fixed-model-factory-roster-successor.yml "
        "--repo acme/widgets --ref main -f delay_seconds=240"
    ]


def test_zero_work_with_empty_backlog_ends_a_legacy_chain(tmp_path: Path) -> None:
    """No tick budget (old caller) keeps its prior empty-tick behavior."""
    result, calls = _run_chain(tmp_path, '{"issues": [], "prs": []}')
    assert result.returncode == 0, result.stderr
    assert "no bounded session" in result.stdout
    assert calls == []


def test_zero_work_with_empty_backlog_keeps_a_bounded_session(tmp_path: Path) -> None:
    """Issue #519: zero work spends a tick and chains instead of ending."""
    result, calls = _run_chain(
        tmp_path, '{"issues": [], "prs": []}', ROSTER_TICKS_REMAINING="1"
    )
    assert result.returncode == 0, result.stderr
    assert "chaining bounded roster successor" in result.stdout
    assert calls == [
        "gh workflow run fixed-model-factory-roster-successor.yml "
        "--repo acme/widgets --ref main -f delay_seconds=240 -f roster_ticks_remaining=0"
    ]


def test_zero_work_with_unknown_backlog_schedules_successor(tmp_path: Path) -> None:
    result, calls = _run_chain(tmp_path, None)
    assert result.returncode == 0, result.stderr
    assert "discovery backlog is unknown" in result.stdout
    assert len(calls) == 1


def test_budget_unreadable_defers_to_quota_reset_like_quota(tmp_path: Path) -> None:
    result, calls = _run_chain(
        tmp_path, '{"issues": [], "prs": []}',
        BUDGET_UNREADABLE="true", DISPATCHED_COUNT="2",
    )
    assert result.returncode == 0, result.stderr
    assert len(calls) == 1
    assert calls[0].startswith(
        "gh workflow run fixed-model-factory-roster-successor.yml "
        "--repo acme/widgets --ref main -f delay_seconds="
    )
    assert 120 <= int(calls[0].rsplit("=", 1)[1]) <= 140


def test_budget_unreadable_with_invalid_reset_epoch_dispatches_nothing(tmp_path: Path) -> None:
    result, calls = _run_chain(
        tmp_path, '{"issues": [], "prs": []}',
        BUDGET_UNREADABLE="true", API_RESET_EPOCH="not-an-epoch",
    )
    assert result.returncode != 0
    assert calls == []


def test_caller_ingress_roster_runs_share_one_lane() -> None:
    """Plain passes share one lane so they cannot pile up on the GitHub limit."""
    workflow = load_workflow(DISPATCHER_PATH)
    group = workflow["concurrency"]["group"]
    first = resolved_group(group, {"mode": "roster"}, github={"run_id": "111"})
    second = resolved_group(group, {"mode": "roster"}, github={"run_id": "222"})
    assert first == second == "factory-dispatch-roster"
    assert resolved_group(group, {}, github={"event_name": "schedule"}) == first
    assert resolved_group(group, {"source_run_id": "9"}) == first
    # A run that queues no successor must not replace a pending chain run.
    for other, event in (({"mode": "smoke"}, "workflow_dispatch"), ({}, "push")):
        assert resolved_group(group, other, github={"event_name": event}) != first
    provider = resolved_group(group, {"provider": "openai", "model": "auto"})
    assert provider == resolved_group(
        group, {"provider": "openai", "model": "auto"}, github={"run_id": "999"}
    )
