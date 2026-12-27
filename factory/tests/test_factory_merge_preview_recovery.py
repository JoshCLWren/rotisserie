"""Recover infrastructure-ended exact preview CI without repeating product failures."""

from __future__ import annotations

import importlib
from pathlib import Path
from unittest.mock import Mock, patch

from tests.test_factory_merge_preview_reuse import git, prepared, probe

quota = importlib.import_module("factory_drain_quota")


def exercise(
    path: Path,
    conclusion: str,
    jobs: list[dict[str, object]],
    *,
    attempt: int = 1,
    budget: bool = True,
    current: bool = True,
    pending: bool = False,
) -> tuple[object, ...]:
    path.mkdir()
    work, base, candidate = prepared(path)
    built = probe.build_synthetic(work, base, [candidate], "initial")
    ref = f"refs/heads/{built.branch}"
    run = {
        "id": 123,
        "head_sha": built.sha,
        "status": "completed",
        "conclusion": conclusion,
        "event": "workflow_dispatch",
        "run_attempt": attempt,
    }
    health = {
        "sha": built.sha,
        "state": "red",
        "pending": ["other CI"] if pending else [],
        "runs": [
            {
                "id": 123,
                "workflow": "ci.yml",
                "event": "workflow_dispatch",
                "status": "completed",
                "conclusion": conclusion,
            }
        ],
    }
    failed = Mock()
    full = Mock()
    state = {"health": health}
    with (
        patch.object(probe.mh, "run_details", return_value=run),
        patch.object(
            probe.mh, "failed_jobs_page", return_value={"total_count": len(jobs), "jobs": jobs}
        ),
        patch.object(probe.mh, "rerun_failed_jobs", failed),
        patch.object(probe.mh, "_gh", full),
        patch.object(probe.mh, "main_sha", return_value=base if current else candidate.head),
        patch.object(quota, "check", return_value=([], budget)),
    ):
        def check(run_id: str) -> object:
            return probe.probe_prefix(
                work,
                "fixture/repo",
                base,
                [candidate],
                run_id,
                timeout=120,
                interval=0,
                claim_sha=base,
                claim_pr=candidate.pr,
                evaluate_fn=lambda *args: state["health"],
                dispatch_fn=lambda *args: [],
                refresh_fn=lambda *args: True,
            )

        result = check("retry")
        kept = bool(git(work, "ls-remote", "origin", ref))
        if result.state == "pending":
            state["health"] = {"state": "green"}
            later = check("later")
            assert later.state == "green" and later.sha == built.sha
            assert not git(work, "ls-remote", "origin", ref)
    return result, failed, full, kept, built.sha


def job(conclusion: str, job_id: int = 1) -> dict[str, object]:
    return {"id": job_id, "name": "CI", "status": "completed", "conclusion": conclusion}


def test_cancelled_startup_and_timeout_retry_same_run_once(tmp_path: Path) -> None:
    for conclusion, jobs in (
        ("cancelled", [job("cancelled")]),
        ("startup_failure", []),
        ("timed_out", [job("timed_out")]),
    ):
        result, failed, full, kept, sha = exercise(tmp_path / conclusion, conclusion, jobs)
        assert result.state == "pending" and result.sha == sha and kept
        if jobs:
            failed.assert_called_once_with("fixture/repo", 123)
            full.assert_not_called()
        else:
            failed.assert_not_called()
            full.assert_called_once_with(
                ["api", "-X", "POST", "repos/fixture/repo/actions/runs/123/rerun"]
            )


def test_product_failure_or_unknown_does_not_rerun(tmp_path: Path) -> None:
    for n, (conclusion, jobs, expected) in enumerate(
        (
            ("failure", [job("failure")], "red"),
            ("cancelled", [job("failure"), job("cancelled", 2)], "red"),
            ("cancelled", [job("cancelled"), job("cancelled")], "error"),
            ("action_required", [job("action_required")], "error"),
            ("cancelled", [job("unknown")], "error"),
            ("unknown", [], "error"),
        )
    ):
        result, failed, full, kept, _ = exercise(tmp_path / str(n), conclusion, jobs)
        assert result.state == expected
        assert kept == (expected == "error")
        failed.assert_not_called()
        full.assert_not_called()


def test_spent_budget_moved_main_and_attempt_are_safe_holds(tmp_path: Path) -> None:
    for name, opts in (
        ("spent", {"attempt": 2}),
        ("unknown-attempt", {"attempt": 0}),
        ("budget", {"budget": False}),
        ("main", {"current": False}),
        ("pending", {"pending": True}),
    ):
        result, failed, full, kept, _ = exercise(
            tmp_path / name, "cancelled", [job("cancelled")], **opts
        )
        assert result.state == "error" and kept
        failed.assert_not_called()
        full.assert_not_called()
