"""Lost-wakeup lifecycle for factory wake coalescing (#552)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

from tests.test_factory_wake_dispatch import _step_script

FACTORY = Path(__file__).resolve().parents[1]


def _write_executable(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


def _wake_lifecycle_harness(
    tmp_path: Path, title: str = "Factory dispatch · pr:42"
) -> tuple[dict[str, str], Path, Path]:
    """Stateful gh stub: the runs API applies the helper's own --jq filter
    (via the real jq) to the fixture runs; a dispatch queues a new run."""
    runs_file = tmp_path / "runs.json"
    calls = tmp_path / "calls"
    real_jq = shutil.which("jq")
    assert real_jq, "jq is required to evaluate the helper's --jq filter"
    _write_executable(
        tmp_path / "gh",
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "$*" >> "{calls}"\n'
        'if [[ "$1 $2" == "workflow run" ]]; then\n'
        f'  {real_jq} --arg t "{title}" '
        f'\'.workflow_runs += [{{"status":"queued","display_title":$t}}]\' '
        f'"{runs_file}" > "{runs_file}.tmp" && mv "{runs_file}.tmp" "{runs_file}"\n'
        "  exit 0\nfi\n"
        'expr=""; prev=""\n'
        'for a in "$@"; do [[ "$prev" == "--jq" ]] && expr="$a"; prev="$a"; done\n'
        f'{real_jq} -r "$expr" "{runs_file}"\n',
    )
    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "GITHUB_REPOSITORY": "acme/widgets",
    }
    return env, runs_file, calls


def test_wake_during_in_progress_pass_schedules_exactly_one_follow_up(tmp_path: Path) -> None:
    """Lost-wakeup regression (#552): an in-progress pass read state when it
    started, so a wake landing mid-pass must dispatch one follow-up queued
    behind it; further wakes coalesce onto that queued run, a wake during
    the follow-up queues exactly one more, and no wake means no follow-up."""
    env, runs_file, calls = _wake_lifecycle_harness(tmp_path)
    title = "Factory dispatch · pr:42"
    runs_file.write_text(
        json.dumps({"workflow_runs": [{"status": "in_progress", "display_title": title}]})
    )

    def fire() -> str:
        script = (
            "source .github/scripts/factory-wake-dispatch.sh\n"
            "if factory_wake_pending_for fixed-model-factory-dispatch.yml "
            '"Factory dispatch · pr:42" "PR #42"; then echo SUPPRESSED; '
            "else factory_wake_dispatch gh workflow run fixed-model-factory-dispatch.yml "
            "--repo acme/widgets --ref main -f target=pr:42 -f action=advance "
            "&& echo DISPATCHED; fi\n"
        )
        result = subprocess.run(
            ["bash", "-c", script], cwd=FACTORY, env=env, text=True, capture_output=True
        )
        assert result.returncode == 0, result.stderr
        return result.stdout

    def statuses() -> list[str]:
        return [r["status"] for r in json.loads(runs_file.read_text())["workflow_runs"]]

    def advance() -> None:
        """Complete the running pass; the serial lane starts the queued one."""
        payload = json.loads(runs_file.read_text())
        runs = payload["workflow_runs"]
        for run in runs:
            if run["status"] == "in_progress":
                run["status"] = "completed"
                break
        for run in runs:
            if run["status"] == "queued":
                run["status"] = "in_progress"
                break
        runs_file.write_text(json.dumps(payload))

    def dispatches() -> int:
        if not calls.exists():
            return 0
        return sum(
            line.startswith("workflow run")
            for line in calls.read_text(encoding="utf-8").splitlines()
        )

    # Wake mid-pass: exactly one follow-up is queued behind the running pass.
    assert "DISPATCHED" in fire()
    assert statuses() == ["in_progress", "queued"]
    # A burst during the same pass coalesces onto that queued follow-up.
    assert "SUPPRESSED" in fire()
    assert "SUPPRESSED" in fire()
    assert statuses() == ["in_progress", "queued"]
    # The follow-up pass starts; a wake mid-follow-up queues exactly one more.
    advance()
    assert statuses() == ["completed", "in_progress"]
    assert "DISPATCHED" in fire()
    assert statuses() == ["completed", "in_progress", "queued"]
    assert "SUPPRESSED" in fire()
    # Drain with no further wake: both follow-ups run and nothing repeats.
    advance()
    advance()
    assert statuses() == ["completed", "completed", "completed"]
    assert dispatches() == 2
    # No wake during a pass: it ends and no follow-up is invented.
    runs_file.write_text(
        json.dumps({"workflow_runs": [{"status": "in_progress", "display_title": title}]})
    )
    calls.write_text("", encoding="utf-8")
    advance()
    assert statuses() == ["completed"]
    assert dispatches() == 0


def test_issue_event_after_dispatch_started_gets_one_follow_up(tmp_path: Path) -> None:
    title = "Factory dispatch · issue:42"
    env, runs_file, calls = _wake_lifecycle_harness(tmp_path, title)
    script = _step_script("factory-issue-wakeup.yml", "wake")

    def fire() -> None:
        result = subprocess.run(
            ["bash", "-c", script],
            cwd=FACTORY,
            env={**env, "ISSUE_NUMBER": "42"},
            text=True,
            capture_output=True,
        )
        assert result.returncode == 0, result.stderr

    def dispatches() -> int:
        return sum(line.startswith("workflow run ") for line in calls.read_text().splitlines())

    runs_file.write_text(
        json.dumps(
            {
                "workflow_runs": [
                    {"display_title": title, "status": "in_progress"},
                    {"display_title": "Factory dispatch · issue:43", "status": "queued"},
                ]
            }
        )
    )
    fire()
    assert dispatches() == 1
    fire()
    assert dispatches() == 1  # same issue now has both an in-progress and queued pass
    runs_file.write_text("invalid runs response")
    fire()
    assert dispatches() == 2  # unreadable state cannot suppress the only wake
