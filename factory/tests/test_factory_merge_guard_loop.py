"""The factory's own jobs must not demote an approved, green change.

Live loop (comic-pile PR 8040, 2026-12-25): the change was approved with
CI Summary green, but the merge drain hit a GitHub rate limit in migration
reconciliation and its job reported ``rotisserie / merge-ready`` red on the
head. The guard read that as the change's checks failing and demoted it to
changes-requested. The first fix matched ``rotisserie/`` without the
spaces GitHub puts around the slash in ``rotisserie / merge-ready``, so
the drain kept demoting it (14:03Z run 51796160657). Two fixes: factory
jobs (``rotisserie / <job>``) never count as the change's checks, and a rate-limit deferral skips the drain's
merge mutations and retries next run instead of failing the job.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / ".github" / "scripts"
WORKFLOW = ROOT.parent / ".github" / "workflows" / "factory-ready-merge-drain.yml"
sys.path.insert(0, str(SCRIPTS))

import factory_review_controller_checks as checks  # noqa: E402


def load_guard() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "factory_merge_guard_loop", SCRIPTS / "factory_merge_guard.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


GUARD = load_guard()
DRAIN = {"name": "rotisserie / merge-ready", "state": "FAILURE"}
GREEN = {"name": "CI Summary", "state": "SUCCESS"}


def test_factory_job_check_name_is_the_spaced_caller_job_name() -> None:
    # Exact name GitHub reports for the drain on comic-pile PR 8040's head.
    assert checks.is_factory_job_check("rotisserie / merge-ready")
    assert checks.is_factory_job_check("rotisserie / claim")
    # A product reusable workflow is not a factory job.
    assert not checks.is_factory_job_check("native-rust-roll / Rust tests (shard 1/6)")
    assert not checks.is_factory_job_check("rotisserie-lookalike / merge-ready")


def test_reported_checks_ignore_a_failed_factory_job() -> None:
    result = checks.interpret_reported_checks([GREEN, DRAIN], advisory=set())
    assert result == {"decision": "pass", "reason": "all reported checks are successful"}


def test_reported_checks_ignore_a_pending_factory_job() -> None:
    pending = {"name": "rotisserie / merge-ready", "state": "IN_PROGRESS"}
    assert checks.interpret_reported_checks([GREEN, pending], advisory=set())["decision"] == "pass"


def test_reported_checks_still_deny_a_real_failure_beside_a_factory_job() -> None:
    red = {"name": "rust-roll", "state": "FAILURE"}
    result = checks.interpret_reported_checks([GREEN, DRAIN, red], advisory=set())
    assert result["decision"] == "deny"
    assert "rust-roll" in result["reason"]
    assert "rotisserie" not in result["reason"]


def test_reported_checks_still_validate_factory_job_rows() -> None:
    malformed = {"name": "rotisserie / merge-ready"}
    result = checks.interpret_reported_checks([GREEN, malformed], advisory=set())
    assert result["decision"] == "retry"


def test_required_checks_ignore_a_failed_factory_job() -> None:
    result = checks.interpret_required_checks([GREEN, DRAIN], command_status=1, stderr="")
    assert result["decision"] == "pass"


def test_required_checks_with_only_factory_jobs_have_no_ci_evidence() -> None:
    result = checks.interpret_required_checks([DRAIN], command_status=1, stderr="")
    assert result["decision"] == "retry"
    assert "blocked until CI runs" in result["reason"]


def test_required_checks_without_names_still_count() -> None:
    result = checks.interpret_required_checks([{"state": "FAILURE"}], command_status=1, stderr="")
    assert result["decision"] == "deny"


def test_required_checks_still_validate_factory_job_rows() -> None:
    result = checks.interpret_required_checks(
        [GREEN, {"name": "rotisserie / merge-ready"}], command_status=0, stderr=""
    )
    assert result["decision"] == "retry"


def test_merge_guard_check_rows_exclude_factory_jobs() -> None:
    calls: list[list[str]] = []

    def gh(args: list[str]) -> str:
        calls.append(list(args))
        return (
            "CI Summary\tcompleted\tsuccess\n"
            "rotisserie / merge-ready\tcompleted\tfailure\n"
            "rotisserie / review\tin_progress\t\n"
        )

    rows = GUARD._check_run_rows("owner/repo", "a" * 40, gh=gh)
    assert rows == [("completed", "success")]
    assert GUARD.interpret_check_runs(rows) == "success"
    assert ".name" in " ".join(calls[0])


def test_merge_guard_with_only_factory_jobs_reports_no_checks() -> None:
    def gh(_args: list[str]) -> str:
        return "rotisserie / merge-ready\tcompleted\tfailure\n"

    rows = GUARD._check_run_rows("owner/repo", "a" * 40, gh=gh)
    assert rows == []
    assert GUARD.interpret_check_runs(rows) == "unknown"


def _drain_steps() -> list[dict[str, object]]:
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    return workflow["jobs"]["merge-ready"]["steps"]


def test_rate_limit_deferral_skips_every_merge_mutation_step() -> None:
    steps = {str(step.get("name")): step for step in _drain_steps()}
    assert steps["Reconcile serialized migration finalization lane"]["id"] == "migration_lane"
    for name in (
        "Recover held or missing workflow runs on factory PR heads",
        "Strip stale approved labels and promote formal approvals",
        "Check main health before merging",
        "Reconcile factory auto-merge requests",
        "Drain exact-head ready factory PRs",
    ):
        assert "steps.migration_lane.outputs.deferred != 'true'" in str(steps[name]["if"]), name
    drain_if = str(steps["Drain exact-head ready factory PRs"]["if"])
    assert "steps.main_health.outputs.state == 'green'" in drain_if
    assert "steps.main_health.outputs.state == 'red'" in drain_if


def _run_migration_step(tmp_path: Path, result: str) -> tuple[int, str, str]:
    step = next(
        s
        for s in _drain_steps()
        if s.get("name") == "Reconcile serialized migration finalization lane"
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    fake_python = bin_dir / "python3"
    fake_python.write_text(
        "#!/usr/bin/env bash\nprintf '%s' \"${FAKE_RESULT:-}\"\n", encoding="utf-8"
    )
    fake_python.chmod(0o755)
    output = tmp_path / "github-output"
    summary = tmp_path / "github-summary"
    output.write_text("", encoding="utf-8")
    summary.write_text("", encoding="utf-8")
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "FAKE_RESULT": result,
        "GITHUB_OUTPUT": str(output),
        "GITHUB_STEP_SUMMARY": str(summary),
    }
    proc = subprocess.run(
        ["bash", "-c", str(step["run"])],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    return proc.returncode, output.read_text(encoding="utf-8"), proc.stdout + proc.stderr


def test_migration_rate_limit_deferral_exits_clean_and_marks_deferred(tmp_path: Path) -> None:
    code, output, log = _run_migration_step(
        tmp_path, '{"reason": "github_api_rate_limit", "status": "deferred"}'
    )
    assert code == 0, log
    assert "deferred=true" in output


def test_migration_success_releases_the_drain(tmp_path: Path) -> None:
    code, output, log = _run_migration_step(tmp_path, '{"lanes": {}, "holder": null}')
    assert code == 0, log
    assert "deferred=false" in output


@pytest.mark.parametrize("result", ["", "not json", '{"status": "deferred"}', "{}"])
def test_migration_malformed_or_empty_result_still_fails(tmp_path: Path, result: str) -> None:
    code, _output, log = _run_migration_step(tmp_path, result)
    assert code == 1, log
