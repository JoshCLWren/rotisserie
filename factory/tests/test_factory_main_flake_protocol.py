"""Bounded flake protocol for a red main (issue #711).

The classification is pure policy and the one GitHub rerun is bounded: these
tests use an in-memory fake, never live ``gh``.
"""

from __future__ import annotations

import importlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

from tests.workflow_files import adopter_view

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / ".github" / "scripts"
SHA = "a" * 40

# Import the one real module instance through the normal import machinery. A
# spec-loaded copy would be a second module: factory_main_repair_owner imports
# ``factory_main_health`` by name, so it would keep the live ``_gh`` and its own
# GitHubError class would escape main()'s ``except GitHubError``.
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
HEALTH = importlib.import_module("factory_main_health")


def job(
    name: str,
    *,
    conclusion: str = "failure",
    status: str = "completed",
    job_id: int = 1,
) -> dict[str, object]:
    return {"id": job_id, "name": name, "status": status, "conclusion": conclusion}


def jobs(*rows: dict[str, object]) -> dict[str, object]:
    return {"jobs": list(rows), "total_count": len(rows)}


# --- the pure classification table -------------------------------------------


@pytest.mark.parametrize(
    ("rows", "attempt", "action"),
    [
        # A single failed job on the first attempt is the only rerun case.
        ((job("race test"),), 1, "rerun"),
        # The one bounded rerun is spent: a second red attempt stops.
        ((job("race test"),), 2, "stop"),
        # Two failed jobs are not a single-job flake.
        ((job("a", job_id=1), job("b", job_id=2)), 1, "stop"),
        # A failed run whose jobs all passed is uncertain, not a flake.
        ((job("ok", conclusion="success"),), 1, "stop"),
        # No completed failing job at all is uncertain too.
        ((), 1, "stop"),
        # Queued work is not a completed failure.
        ((job("still running", status="in_progress", conclusion=""),), 1, "stop"),
        # A held run needs approval, not a rerun.
        ((job("held", conclusion="action_required"),), 1, "stop"),
        # An unknown conclusion is uncertain, never a flake.
        ((job("weird", conclusion=""),), 1, "stop"),
    ],
)
def test_classification_table(
    rows: tuple[dict[str, object], ...], attempt: int, action: str
) -> None:
    assert HEALTH.flake_recovery(jobs(*rows), run_attempt=attempt)["action"] == action


def test_malformed_jobs_page_is_uncertain_and_stops() -> None:
    decision = HEALTH.flake_recovery({"jobs": "nope"}, run_attempt=1)
    assert decision["action"] == "stop"
    assert "cannot classify" in decision["reason"]


def test_truncated_jobs_page_is_uncertain() -> None:
    """One page cannot prove a single-job flake when GitHub reports more jobs."""
    decision = HEALTH.flake_recovery(
        {"jobs": [job("race test")], "total_count": 101}, run_attempt=1
    )
    assert decision["action"] == "stop"
    assert decision["failed_jobs"] == []
    assert "incomplete" in decision["reason"]


def test_single_job_decision_quotes_the_job() -> None:
    decision = HEALTH.flake_recovery(jobs(job("race test")), run_attempt=1)
    assert decision["failed_jobs"] == ["race test"]
    assert "race test" in decision["reason"]


def test_multi_job_stop_quotes_every_job() -> None:
    decision = HEALTH.flake_recovery(
        jobs(job("a", job_id=1), job("b", job_id=2)), run_attempt=1
    )
    assert decision["failed_jobs"] == ["a", "b"]


def test_rerun_green_restores_the_normal_lane() -> None:
    """The same run id's new conclusion is the only evidence that reopens merges."""
    run = {
        "id": 7,
        "path": ".github/workflows/ci.yml",
        "event": "push",
        "head_sha": SHA,
        "status": "completed",
        "conclusion": "failure",
    }
    assert HEALTH.classify({"workflow_runs": [run]}, SHA)["state"] == "red"
    rerun_green = {**run, "conclusion": "success"}
    assert HEALTH.classify({"workflow_runs": [rerun_green]}, SHA)["state"] == "green"


# --- bounded rerun against a fake GitHub --------------------------------------


class FakeMain:
    """One red main run whose jobs and attempt the test controls."""

    def __init__(self) -> None:
        self.attempt = 1
        self.failed: tuple[str, ...] = ("race test",)
        self.extra_passing = 0
        self.total_count: int | None = None
        self.conclusion = "failure"
        self.reruns: list[int] = []
        self.jobs_reads = 0

    def gh(self, args: list[str], *, payload: object | None = None) -> str:
        method, path = args[2], args[3]
        repo = "repos/o/r/"
        assert path.startswith(repo)
        path = path[len(repo):]
        if path == "commits/main":
            return json.dumps({"sha": SHA})
        if path.startswith("actions/workflows/"):
            run = {
                "id": 7,
                "path": ".github/workflows/ci.yml",
                "name": "CI",
                "event": "push",
                "head_sha": SHA,
                "status": "completed",
                "conclusion": self.conclusion,
            }
            return json.dumps({"workflow_runs": [run]})
        if path == "actions/runs/7":
            return json.dumps(
                {"head_sha": SHA, "status": "completed", "run_attempt": self.attempt}
            )
        if path.startswith("actions/runs/7/jobs"):
            self.jobs_reads += 1
            rows = [job(name, job_id=index + 1) for index, name in enumerate(self.failed)]
            rows += [
                job(f"passing {index}", conclusion="success", job_id=100 + index)
                for index in range(self.extra_passing)
            ]
            total = len(rows) if self.total_count is None else self.total_count
            return json.dumps({"jobs": rows, "total_count": total})
        if path == "actions/runs/7/rerun-failed-jobs" and method == "POST":
            self.reruns.append(7)
            return ""
        if path == "issues?state=open&labels=main-breakage&per_page=100":
            return json.dumps([])
        if path == "pulls?state=open&per_page=100":
            return json.dumps([])
        raise AssertionError(f"unexpected gh call {args}")


def _forbid_live_gh(*args: object, **kwargs: object) -> None:
    raise AssertionError("flake-protocol tests must never run live gh")


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeMain:
    github = FakeMain()
    monkeypatch.setattr(HEALTH, "_gh", github.gh)
    # Guard: even a code path that bypassed the stub fails the test here
    # instead of opening a live gh subprocess.
    monkeypatch.setattr(subprocess, "run", _forbid_live_gh)
    monkeypatch.delenv("FACTORY_MAIN_CI_WORKFLOWS", raising=False)
    return github


def test_repair_owner_imports_the_module_the_tests_stub() -> None:
    owner = importlib.import_module("factory_main_repair_owner")
    assert owner.health is HEALTH


def test_red_main_spends_one_rerun_then_stops(fake: FakeMain) -> None:
    decision = HEALTH.recover_failed_main_run("o/r", HEALTH.evaluate("o/r", SHA))
    assert decision["action"] == "rerun"
    assert decision["failed_jobs"] == ["race test"]
    assert fake.reruns == [7]
    assert fake.jobs_reads == 1
    # The rerun's second red attempt is never rerun again, or even re-read.
    fake.attempt = 2
    stopped = HEALTH.recover_failed_main_run("o/r", HEALTH.evaluate("o/r", SHA))
    assert stopped["action"] == "stop"
    assert fake.reruns == [7]
    assert fake.jobs_reads == 1


def test_truncated_jobs_page_stops_without_a_rerun(
    fake: FakeMain, capsys: pytest.CaptureFixture[str]
) -> None:
    """100 rows with total_count=101: a hidden second failure must not be rerun."""
    fake.extra_passing = 99
    fake.total_count = 101
    assert HEALTH.main(["ensure-verification", "--repo", "o/r"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["main"]["state"] == "red"
    assert out["recovery"]["action"] == "stop"
    assert "run 7" in out["recovery"]["reason"]
    assert "incomplete" in out["recovery"]["reason"]
    assert fake.jobs_reads == 1
    assert fake.reruns == []


def test_ensure_verification_reports_pending_after_rerun(
    fake: FakeMain, capsys: pytest.CaptureFixture[str]
) -> None:
    assert HEALTH.main(["ensure-verification", "--repo", "o/r"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["main"]["state"] == "pending"
    assert out["recovery"]["action"] == "rerun"
    assert fake.reruns == [7]
    # A rerun is not a repair-owner case: the verdict is still pending.
    assert "repair_owner" not in out


def test_multi_job_failure_stops_without_a_rerun(
    fake: FakeMain, capsys: pytest.CaptureFixture[str]
) -> None:
    fake.failed = ("a", "b")
    assert HEALTH.main(["ensure-verification", "--repo", "o/r"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["main"]["state"] == "red"
    assert out["recovery"]["action"] == "stop"
    assert fake.reruns == []


def test_green_main_keeps_the_fast_path(
    fake: FakeMain, capsys: pytest.CaptureFixture[str]
) -> None:
    fake.conclusion = "success"
    assert HEALTH.main(["ensure-verification", "--repo", "o/r"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["main"]["state"] == "green"
    assert "recovery" not in out
    assert out["repair_owner"] == {}
    assert fake.jobs_reads == 0
    assert fake.reruns == []


def test_multiple_failed_main_runs_stop_without_a_rerun(fake: FakeMain) -> None:
    health = {
        "sha": SHA,
        "state": "red",
        "runs": [
            {"id": 7, "workflow": "ci.yml", "event": "push",
             "status": "completed", "conclusion": "failure"},
            {"id": 8, "workflow": "rust.yml", "event": "push",
             "status": "completed", "conclusion": "failure"},
        ],
        "failing": ["ci.yml run 7 (failure)", "rust.yml run 8 (failure)"],
    }
    decision = HEALTH.recover_failed_main_run("o/r", health)  # type: ignore[arg-type]
    assert decision["action"] == "stop"
    assert "7, 8" in str(decision["reason"])
    assert fake.reruns == []


def test_drain_step_quotes_the_protocol() -> None:
    drain = adopter_view("factory-ready-merge-drain.yml")
    assert "Main flake protocol" in drain
    assert ".recovery.failed_jobs" in drain
    assert "Never merge into red main" in drain
