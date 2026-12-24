"""Wake dispatches survive transient GitHub failures without failing sessions."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

import yaml
from tests.roster_dispatch_source import ROSTER_SCRIPT, roster_dispatch_source
from tests.workflow_files import REUSABLE, adopter_view, own_steps

FACTORY = Path(__file__).resolve().parents[1]
HELPER = FACTORY / ".github" / "scripts" / "factory-wake-dispatch.sh"


def _write_executable(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


def _stub_tools(tmp_path: Path, *, failures: int, error: str) -> dict[str, str]:
    calls = tmp_path / "calls"
    count = tmp_path / "count"
    sleeps = tmp_path / "sleeps"
    _write_executable(
        tmp_path / "gh",
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "$*" >> "{calls}"\n'
        'if [[ "$1 $2" == "workflow run" ]]; then\n'
        f'  n=$(( $(cat "{count}" 2>/dev/null || echo 0) + 1 )); echo "$n" > "{count}"\n'
        f"  if (( n <= {failures} )); then printf '%s\\n' \"${{ERROR}}\" >&2; exit 1; fi\n"
        "fi\n"
        "exit 0\n",
    )
    _write_executable(
        tmp_path / "sleep",
        f'#!/usr/bin/env bash\nprintf "%s\\n" "$*" >> "{sleeps}"\n',
    )
    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "CALLS": str(calls),
        "SLEEPS": str(sleeps),
        "ERROR": error,
        "GITHUB_REPOSITORY": "acme/widgets",
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
    }
    return env


def _wake_calls(tmp_path: Path) -> list[str]:
    calls = tmp_path / "calls"
    if not calls.exists():
        return []
    return [
        line
        for line in calls.read_text(encoding="utf-8").splitlines()
        if line.startswith("workflow run")
    ]


def _sleeps(tmp_path: Path) -> list[str]:
    sleeps = tmp_path / "sleeps"
    return sleeps.read_text(encoding="utf-8").split() if sleeps.exists() else []


def _run_helper(
    tmp_path: Path, *, failures: int, error: str, extra: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    env = _stub_tools(tmp_path, failures=failures, error=error)
    env.update(extra or {})
    script = (
        "source .github/scripts/factory-wake-dispatch.sh\n"
        "factory_wake_dispatch gh workflow run demo.yml --repo acme/widgets\n"
    )
    return subprocess.run(
        ["bash", "-c", script], cwd=FACTORY, env=env, text=True, capture_output=True
    )


def _step_script(workflow: str, job: str) -> str:
    parsed: dict[str, Any] = yaml.safe_load(adopter_view(workflow))
    return str(own_steps(parsed["jobs"][job])[0]["run"])


def _run_step(
    tmp_path: Path, script: str, *, failures: int, error: str, extra: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    env = _stub_tools(tmp_path, failures=failures, error=error)
    env.update(extra or {})
    return subprocess.run(
        ["bash", "-c", script], cwd=FACTORY, env=env, text=True, capture_output=True
    )


def test_helper_is_installed_with_the_runtime_and_shared_by_overlay_workflows() -> None:
    paths = (FACTORY / "install" / "overlay-paths.txt").read_text(encoding="utf-8")
    assert ".github/scripts/factory-wake-dispatch.sh" in paths or ".github/scripts/" in paths
    for workflow in ("factory-pr-review-wakeup.yml", "fixed-model-factory-dispatch.yml"):
        source = (REUSABLE / workflow).read_text(encoding="utf-8")
        assert "source .github/scripts/factory-wake-dispatch.sh" in source


def test_helper_retries_transient_failures_with_exponential_backoff(tmp_path: Path) -> None:
    result = _run_helper(tmp_path, failures=2, error="HTTP 500: Failed to run workflow dispatch")
    assert result.returncode == 0, result.stderr
    assert len(_wake_calls(tmp_path)) == 3
    assert _sleeps(tmp_path) == ["15", "30"]


def test_helper_stops_after_the_attempt_budget(tmp_path: Path) -> None:
    result = _run_helper(
        tmp_path, failures=99, error="HTTP 500: Failed", extra={"FACTORY_WAKE_ATTEMPTS": "3"}
    )
    assert result.returncode == 1
    assert len(_wake_calls(tmp_path)) == 3
    assert "attempt 2/3" in result.stdout


def test_helper_does_not_retry_a_permanent_rejection(tmp_path: Path) -> None:
    result = _run_helper(
        tmp_path, failures=99, error="HTTP 422: Workflow does not have 'workflow_dispatch' trigger"
    )
    assert result.returncode == 2
    assert len(_wake_calls(tmp_path)) == 1
    assert "not retrying" in result.stdout


def test_helper_does_not_retry_bad_credentials(tmp_path: Path) -> None:
    result = _run_helper(
        tmp_path, failures=99, error="HTTP 403: Resource not accessible by integration"
    )
    assert result.returncode == 4
    assert len(_wake_calls(tmp_path)) == 1


def test_helper_reports_rate_limits_for_caller_deferral(tmp_path: Path) -> None:
    result = _run_helper(
        tmp_path, failures=99, error="HTTP 403: API rate limit exceeded for installation"
    )
    assert result.returncode == 3
    assert len(_wake_calls(tmp_path)) == 1


def test_helper_never_sleeps_in_lock_mode(tmp_path: Path) -> None:
    result = _run_helper(
        tmp_path,
        failures=2,
        error="HTTP 500: Failed",
        extra={"FACTORY_WAKE_NO_SLEEP": "1", "FACTORY_WAKE_ATTEMPTS": "3"},
    )
    assert result.returncode == 0, result.stderr
    assert len(_wake_calls(tmp_path)) == 3
    assert _sleeps(tmp_path) == []


def test_entry_completion_signal_dispatches_roster_directly_with_source_run(tmp_path: Path) -> None:
    script = _step_script("free-model-factory-entry.yml", "signal_completion")
    result = _run_step(
        tmp_path, script, failures=0, error="HTTP 500: Failed", extra={"GITHUB_RUN_ID": "98765"}
    )
    assert result.returncode == 0, result.stderr
    assert _wake_calls(tmp_path) == [
        "workflow run fixed-model-factory-dispatch.yml --repo acme/widgets --ref main "
        "-f mode=roster -f source_run_id=98765"
    ]
    assert "dispatcher_wakeups=1 source_run_id=98765" in result.stdout


def test_entry_completion_signal_follows_persist_outcome_and_is_minimal() -> None:
    workflow = yaml.safe_load(adopter_view("free-model-factory-entry.yml"))
    signal = workflow["jobs"]["signal_completion"]
    assert set(signal["needs"]) == {"run", "persist_outcome"}
    assert signal["if"] == "${{ always() }}"
    assert signal["permissions"] == {"actions": "write", "contents": "read"}
    assert "concurrency" not in signal
    steps = own_steps(signal)
    assert len(steps) == 1
    for obsolete in ("factory-store", "actions/checkout", "factory_state_ledger.py"):
        assert obsolete not in steps[0]["run"]
    assert "-f mode=roster" in steps[0]["run"]
    assert '-f source_run_id="$GITHUB_RUN_ID"' in steps[0]["run"]
    assert "cron: '7 * * * *'" in adopter_view("fixed-model-factory-dispatch.yml")


def _entry_assignment_writers(workflows: Path, scripts: Path) -> list[Path]:
    writers = []
    paths = [*workflows.glob("*.yml"), *scripts.rglob("*.sh")]
    for path in paths:
        source = path.read_text(encoding="utf-8")
        if (
            "gh workflow run free-model-factory-entry.yml" in source
            or "actions/workflows/free-model-factory-entry.yml/dispatches" in source
        ):
            writers.append(path)
    return writers


def test_dispatcher_is_the_only_entry_assignment_writer() -> None:
    """No refill clone can reconstruct the queue or lease independently."""
    roster_dispatch_source()  # Require the dispatcher to invoke the extracted writer.
    assert _entry_assignment_writers(
        FACTORY.parent / ".github/workflows", FACTORY / ".github/scripts"
    ) == [ROSTER_SCRIPT]


def test_entry_assignment_writer_scan_detects_nested_duplicate(tmp_path: Path) -> None:
    workflows = tmp_path / "workflows"
    scripts = tmp_path / "scripts"
    nested = scripts / "nested"
    workflows.mkdir()
    nested.mkdir(parents=True)
    original = scripts / "factory-dispatch-roster-pass.sh"
    duplicate = nested / "duplicate.sh"
    marker = "actions/workflows/free-model-factory-entry.yml/dispatches"
    original.write_text(marker, encoding="utf-8")
    duplicate.write_text(marker, encoding="utf-8")
    assert set(_entry_assignment_writers(workflows, scripts)) == {original, duplicate}


def test_entry_completion_signal_records_a_pending_wake_without_failing(tmp_path: Path) -> None:
    script = _step_script("free-model-factory-entry.yml", "signal_completion")
    result = _run_step(
        tmp_path, script, failures=99, error="HTTP 500: Failed", extra={"GITHUB_RUN_ID": "98765"}
    )
    assert result.returncode == 0, result.stderr
    assert len(_wake_calls(tmp_path)) == 3
    assert "Roster completion wake pending (dispatch_failed)" in (tmp_path / "summary").read_text(
        encoding="utf-8"
    )
    assert _sleeps(tmp_path) == ["15", "30"]


def test_entry_completion_signal_defers_rate_limits_without_retry_storm(tmp_path: Path) -> None:
    script = _step_script("free-model-factory-entry.yml", "signal_completion")
    result = _run_step(
        tmp_path,
        script,
        failures=99,
        error="HTTP 403: API rate limit exceeded for installation",
        extra={"GITHUB_RUN_ID": "98765"},
    )
    assert result.returncode == 0, result.stderr
    assert len(_wake_calls(tmp_path)) == 1
    assert "Roster completion wake pending (rate_limit)" in (tmp_path / "summary").read_text(
        encoding="utf-8"
    )


def test_entry_completion_signal_reports_a_permanent_rejection_once_without_failing(
    tmp_path: Path,
) -> None:
    """A rejected advisory wake degrades to the watchdog; the outcome is persisted."""
    script = _step_script("free-model-factory-entry.yml", "signal_completion")
    result = _run_step(
        tmp_path,
        script,
        failures=99,
        error="HTTP 422: Workflow does not have 'workflow_dispatch' trigger",
        extra={"GITHUB_RUN_ID": "98765"},
    )
    assert result.returncode == 0, result.stderr
    assert len(_wake_calls(tmp_path)) == 1
    assert "workflow_dispatch" in result.stderr
    assert "dispatch rejected (permanent)" in (tmp_path / "summary").read_text(encoding="utf-8")


def test_duplicate_completion_signal_fires_the_identical_roster_dispatch(tmp_path: Path) -> None:
    """A re-fired signal carries the same dedupe inputs; it invents no new work.

    Both fires dispatch roster mode with the same ``source_run_id``. Safety
    against a double claim lives downstream (single-slot dispatcher ingress
    coalescing plus the store claim guard exercised in
    ``test_turso_concurrency``), so an identical duplicate is harmless.
    """
    script = _step_script("free-model-factory-entry.yml", "signal_completion")
    for _ in range(2):
        result = _run_step(
            tmp_path,
            script,
            failures=0,
            error="HTTP 500: Failed",
            extra={"GITHUB_RUN_ID": "98765"},
        )
        assert result.returncode == 0, result.stderr
    expected = (
        "workflow run fixed-model-factory-dispatch.yml --repo acme/widgets --ref main "
        "-f mode=roster -f source_run_id=98765"
    )
    assert _wake_calls(tmp_path) == [expected, expected]


def test_lost_completion_dispatch_recovers_on_the_hourly_roster_tick(tmp_path: Path) -> None:
    """A lost signal leaves a pending wake; the scheduled pass needs no signal.

    The persisted outcome is the truth: the signal job records the pending
    wake and names the hourly watchdog as the recovery path. The dispatcher
    caller's hourly cron and the cadence step's schedule condition prove the
    next pass runs from the calendar and derives work from store/GitHub
    state, never from the lost signal.
    """
    script = _step_script("free-model-factory-entry.yml", "signal_completion")
    result = _run_step(
        tmp_path,
        script,
        failures=99,
        error="HTTP 422: Workflow does not have 'workflow_dispatch' trigger",
        extra={"GITHUB_RUN_ID": "98765"},
    )
    assert result.returncode == 0, result.stderr
    summary = (tmp_path / "summary").read_text(encoding="utf-8")
    assert "dispatch rejected (permanent)" in summary
    assert "hourly watchdog must recover it" in summary

    dispatcher = adopter_view("fixed-model-factory-dispatch.yml")
    assert "cron: '7 * * * *'" in dispatcher
    assert "github.event_name == 'schedule'" in dispatcher
    assert "hourly watchdog cron remains armed" in dispatcher


def test_entry_completion_signal_retries_then_succeeds(tmp_path: Path) -> None:
    script = _step_script("free-model-factory-entry.yml", "signal_completion")
    result = _run_step(
        tmp_path, script, failures=2, error="HTTP 500: Failed", extra={"GITHUB_RUN_ID": "98765"}
    )
    assert result.returncode == 0, result.stderr
    assert len(_wake_calls(tmp_path)) == 3
    assert "dispatcher_wakeups=1 source_run_id=98765" in result.stdout
    assert _sleeps(tmp_path) == ["15", "30"]


def test_issue_wakeup_retries_transients_without_failing_the_bridge(tmp_path: Path) -> None:
    script = _step_script("factory-issue-wakeup.yml", "wake")
    result = _run_step(
        tmp_path,
        script,
        failures=2,
        error="HTTP 500: Failed",
        extra={"ISSUE_NUMBER": "555"},
    )
    assert result.returncode == 0, result.stderr
    assert len(_wake_calls(tmp_path)) == 3


def _run_pending_probe(tmp_path: Path, *, pending_output: str) -> subprocess.CompletedProcess[str]:
    """Run factory_wake_pending_for against a gh stub reporting a pending count."""
    _write_executable(
        tmp_path / "gh",
        "#!/usr/bin/env bash\n"
        'printf "%s\\n" "$*" >> "' + str(tmp_path / "calls") + '"\n'
        'case "$*" in\n'
        "  *actions/workflows/fixed-model-factory-dispatch.yml/runs*) "
        f'printf "%s" "{pending_output}" ;;\n'
        "esac\n",
    )
    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "GITHUB_REPOSITORY": "acme/widgets",
    }
    script = (
        "source .github/scripts/factory-wake-dispatch.sh\n"
        "if factory_wake_pending_for fixed-model-factory-dispatch.yml "
        '"Factory dispatch · pr:42" "PR #42"; then echo SUPPRESSED; '
        "else echo DISPATCH; fi\n"
    )
    return subprocess.run(
        ["bash", "-c", script], cwd=FACTORY, env=env, text=True, capture_output=True
    )


def test_pending_dispatch_suppresses_a_burst_for_the_same_pr(tmp_path: Path) -> None:
    """A burst coalesces onto the already-waiting dispatch for the target."""
    result = _run_pending_probe(tmp_path, pending_output="2")
    assert result.returncode == 0, result.stderr
    assert "A dispatch for PR #42 is already waiting; not sending another" in result.stdout
    assert "SUPPRESSED" in result.stdout


def test_no_pending_dispatch_lets_the_wake_through(tmp_path: Path) -> None:
    """With nothing pending the trigger dispatches normally (no lost wake)."""
    result = _run_pending_probe(tmp_path, pending_output="0")
    assert result.returncode == 0, result.stderr
    assert "DISPATCH" in result.stdout
    assert "not sending another" not in result.stdout


def test_unreadable_pending_count_fails_open_to_a_dispatch(tmp_path: Path) -> None:
    """A failed pending lookup must never suppress the only wake."""
    result = _run_pending_probe(tmp_path, pending_output="")
    assert result.returncode == 0, result.stderr
    assert "DISPATCH" in result.stdout


def test_pr_review_wakeup_collapses_per_pr() -> None:
    """Same-PR bursts keep only the newest wake; distinct PRs run parallel."""
    text = adopter_view("factory-pr-review-wakeup.yml")
    parsed = yaml.safe_load(text)
    concurrency = parsed["concurrency"]
    assert concurrency["group"] == (
        "factory-pr-review-wakeup-${{ github.event.pull_request.number }}"
    )
    assert concurrency["cancel-in-progress"] is True
    assert "queue" not in concurrency
    # The reusable step reuses the shared suppression helper before dispatch.
    wake = (FACTORY.parent / ".github/workflows/factory-pr-review-wakeup.yml").read_text(
        encoding="utf-8"
    )
    assert "factory_wake_pending_for fixed-model-factory-dispatch.yml" in wake
    assert '"Factory dispatch · pr:${PR_NUMBER}"' in wake
    assert wake.index("factory_wake_pending_for") < wake.index(
        "dispatch_with_retry gh workflow run"
    )


def test_issue_wakeup_collapses_per_issue() -> None:
    """The issue bridge keeps its per-target lane and cancels the older wake."""
    parsed = yaml.safe_load(adopter_view("factory-issue-wakeup.yml"))
    concurrency = parsed["concurrency"]
    assert concurrency["group"] == "factory-issue-wakeup-${{ github.event.issue.number }}"
    assert concurrency["cancel-in-progress"] is True
    assert "queue" not in concurrency


def test_hourly_watchdog_remains_the_missed_wake_recovery_path() -> None:
    """Coalescing never replaces the scheduled tick that re-derives work."""
    dispatcher = adopter_view("fixed-model-factory-dispatch.yml")
    assert "cron: '7 * * * *'" in dispatcher
    assert "github.event_name == 'schedule'" in dispatcher


def test_check_wakeup_marks_a_pending_wake_instead_of_failing() -> None:
    source = (REUSABLE / "factory-check-projection.yml").read_text(encoding="utf-8")
    assert "wake_pr" in source
    assert "check wake pending" in source
    assert 'if wake_pr "$pr"; then' in source
