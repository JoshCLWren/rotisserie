"""Wake dispatches survive transient GitHub failures without failing sessions."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

import yaml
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
    assert ".github/scripts/factory-wake-dispatch.sh" in paths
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


def test_completion_drain_retries_a_transient_outage(tmp_path: Path) -> None:
    script = _step_script("factory-completion-drain.yml", "drain")
    result = _run_step(
        tmp_path,
        script,
        failures=2,
        error="HTTP 500: Failed to run workflow dispatch",
        extra={"SOURCE_RUN_ID": "12345"},
    )
    assert result.returncode == 0, result.stderr
    assert len(_wake_calls(tmp_path)) == 3
    assert "dispatcher_wakeups=1" in result.stdout
    assert _sleeps(tmp_path) == ["15", "30"]


def test_completion_drain_records_a_pending_wake_without_failing(tmp_path: Path) -> None:
    script = _step_script("factory-completion-drain.yml", "drain")
    result = _run_step(
        tmp_path, script, failures=99, error="HTTP 500: Failed", extra={"SOURCE_RUN_ID": "12345"}
    )
    assert result.returncode == 0, result.stderr
    assert len(_wake_calls(tmp_path)) == 3
    assert "dispatcher_wakeups=0 deferred=dispatch_failed" in result.stdout
    assert "must recover it" in (tmp_path / "summary").read_text(encoding="utf-8")


def test_completion_drain_reports_a_permanent_rejection_once(tmp_path: Path) -> None:
    script = _step_script("factory-completion-drain.yml", "drain")
    result = _run_step(
        tmp_path,
        script,
        failures=99,
        error="HTTP 422: Workflow does not have 'workflow_dispatch' trigger",
        extra={"SOURCE_RUN_ID": "12345"},
    )
    assert result.returncode != 0
    assert len(_wake_calls(tmp_path)) == 1
    assert "workflow_dispatch" in result.stderr


def test_entry_completion_signal_never_fails_the_worker_session(tmp_path: Path) -> None:
    script = _step_script("free-model-factory-entry.yml", "signal_completion")
    result = _run_step(
        tmp_path, script, failures=99, error="HTTP 500: Failed", extra={"GITHUB_RUN_ID": "98765"}
    )
    assert result.returncode == 0, result.stderr
    assert len(_wake_calls(tmp_path)) == 3
    assert "Completion drain wake pending" in (tmp_path / "summary").read_text(encoding="utf-8")


def test_entry_completion_signal_retries_then_succeeds(tmp_path: Path) -> None:
    script = _step_script("free-model-factory-entry.yml", "signal_completion")
    result = _run_step(
        tmp_path, script, failures=2, error="HTTP 500: Failed", extra={"GITHUB_RUN_ID": "98765"}
    )
    assert result.returncode == 0, result.stderr
    assert len(_wake_calls(tmp_path)) == 3
    assert "completion_drain_wakeups=1" in result.stdout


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


def test_check_wakeup_marks_a_pending_wake_instead_of_failing() -> None:
    source = (REUSABLE / "factory-check-projection.yml").read_text(encoding="utf-8")
    assert "wake_pr" in source
    assert "check wake pending" in source
    assert 'if wake_pr "$pr"; then' in source
