"""Exercise the roster session contract through the reusable workflow steps."""
import os
import subprocess
from pathlib import Path

import pytest
import yaml

from tests.workflow_files import CALLERS, adopter_view

DISPATCH = "fixed-model-factory-dispatch.yml"
SUCCESSOR = "fixed-model-factory-roster-successor.yml"


@pytest.fixture
def run_step(tmp_path: Path):
    calls = tmp_path / "calls"
    gh = tmp_path / "gh"
    gh.write_text('#!/usr/bin/env bash\nprintf "%s\\n" "$*" >> "$CALL_LOG"\n')
    gh.chmod(0o755)
    (tmp_path / "factory-discovery.json").write_text('{"issues": [], "prs": []}')

    def run(workflow: str, job: str, step_id: str, **overrides: str):
        steps = yaml.safe_load(adopter_view(workflow))["jobs"][job]["steps"]
        script = next(step["run"] for step in steps if step_id in (step.get("id"), step.get("name")))
        calls.write_text("")
        env = {
            **os.environ,
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "CALL_LOG": str(calls),
            "GITHUB_REPOSITORY": "acme/widgets",
            "RUNNER_TEMP": str(tmp_path),
            "GITHUB_OUTPUT": str(tmp_path / "outputs"),
            "DISPATCHED_COUNT": "0",
            "DISPATCH_FAILED": "false",
            "UNAVAILABLE_COUNT": "0",
            "QUOTA_DEFERRED": "false",
            "BUDGET_DEFERRED": "false",
            "BUDGET_UNREADABLE": "false",
            "COMPLETION_SOURCE": "",
            **overrides,
        }
        result = subprocess.run(
            ["bash", "-c", "sleep() { :; }\n" + script], env=env, text=True, capture_output=True
        )
        assert result.returncode == 0, result.stderr
        return calls.read_text()

    return run


def test_empty_tick_starts_or_continues_a_bounded_session(run_step) -> None:
    # Issue #519: zero work no longer kills the fast chain. A fresh tick starts
    # a bounded session; each later empty tick spends one and keeps going.
    fresh = run_step(DISPATCH, "dispatch", "chain", ROSTER_TICKS_REMAINING="start")
    assert fresh.count("workflow run") == 1
    assert "-f roster_ticks_remaining=12" in fresh
    started = run_step(
        DISPATCH, "dispatch", "chain", ROSTER_TICKS_REMAINING="start", DISPATCHED_COUNT="1"
    )
    assert started.count("workflow run") == 1
    assert "-f roster_ticks_remaining=12" in started
    idle = run_step(DISPATCH, "dispatch", "chain", ROSTER_TICKS_REMAINING="1")
    assert idle.count("workflow run") == 1
    assert "-f roster_ticks_remaining=0" in idle
    assert not run_step(
        DISPATCH, "dispatch", "chain", ROSTER_TICKS_REMAINING="0", DISPATCHED_COUNT="1"
    )
    # A legacy caller passes no budget: keep its prior empty-tick behavior
    # rather than starting an unbounded chain.
    assert not run_step(DISPATCH, "dispatch", "chain")


def test_successor_and_rescue_forward_the_same_budget(run_step) -> None:
    dispatch = run_step(
        SUCCESSOR, "wait_and_wake", "Wait outside the lease lock and wake one roster cycle",
        DELAY_SECONDS="240", ROSTER_TICKS_REMAINING="0",
    )
    assert dispatch.count("workflow run") == 1
    assert "-f mode=roster -f roster_ticks_remaining=0" in dispatch
    rescue = run_step(
        DISPATCH, "chain_rescue", "Queue roster successor with backoff",
        RESCUE_DELAY="240", RESCUE_ROSTER_TICKS="1",
    )
    assert rescue.count("workflow run") == 1
    assert "-f delay_seconds=240 -f roster_ticks_remaining=1" in rescue
    for caller in (DISPATCH, SUCCESSOR):
        assert "roster_ticks_remaining: ${{ inputs.roster_ticks_remaining" in (
            CALLERS / caller
        ).read_text()
