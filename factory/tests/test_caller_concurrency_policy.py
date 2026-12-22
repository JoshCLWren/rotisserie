"""Caller concurrency policy: collapse reads, serialise writes, per target.

A future template edit that silently drops the policy fails here.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

FACTORY = Path(__file__).resolve().parents[1]
CALLERS = FACTORY / "install" / "callers"
REUSABLE = FACTORY.parent / ".github" / "workflows"
SPEC = importlib.util.spec_from_file_location(
    "rotisserie_install_concurrency", FACTORY / "install" / "install.py"
)
assert SPEC and SPEC.loader
install = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = install
SPEC.loader.exec_module(install)

REF = "a" * 40


def _concurrency(name: str) -> dict:
    return yaml.safe_load((CALLERS / name).read_text(encoding="utf-8"))["concurrency"]


def _job_concurrency(name: str, job: str) -> dict:
    workflow = yaml.safe_load((REUSABLE / name).read_text(encoding="utf-8"))
    return workflow["jobs"][job]["concurrency"]


@pytest.mark.parametrize(
    ("name", "target"),
    [
        ("factory-pr-review-wakeup.yml", "github.event.pull_request.number"),
        ("factory-issue-wakeup.yml", "github.event.issue.number"),
    ],
)
def test_wakeups_collapse_per_target(name: str, target: str) -> None:
    concurrency = _concurrency(name)
    assert concurrency["cancel-in-progress"] is True
    assert target in concurrency["group"]
    assert "queue" not in concurrency


def test_check_projection_is_a_durable_writer_that_never_cancels() -> None:
    """The wake job persists a cooldown row no later completion replays."""
    concurrency = _concurrency("factory-check-projection.yml")
    assert concurrency["cancel-in-progress"] is False
    assert "github.event.workflow_run.pull_requests[0].number" in concurrency["group"]


def test_a_later_event_never_cancels_a_waiting_claim() -> None:
    """GitHub keeps one waiting run per group unless told to queue them all."""
    for concurrency in (
        _concurrency("rotisserie-label-claim.yml"),
        _job_concurrency("rotisserie-label-claim.yml", "claim"),
    ):
        assert concurrency["cancel-in-progress"] is False
        assert concurrency["queue"] == "max"


def test_check_wakeup_reusable_backstop_serialises_the_store_write() -> None:
    concurrency = _job_concurrency("factory-check-projection.yml", "wake")
    assert concurrency["cancel-in-progress"] is False
    assert "github.event.workflow_run.pull_requests[0].number" in concurrency["group"]


def test_reconciler_never_cancels_and_keeps_an_issue_write_lane() -> None:
    """The caller cannot see the linked issue, so issue writers share one lane."""
    concurrency = _concurrency("factory-issue-pr-state-reconciler.yml")
    assert concurrency["cancel-in-progress"] is False
    group = concurrency["group"]
    assert "'issue-write'" in group
    assert "github.event.pull_request.number" in group
    assert "github.event.issue.number" in group
    assert group != "factory-issue-pr-state-reconciler"


def test_label_claim_serialises_per_target_and_never_cancels() -> None:
    concurrency = _concurrency("rotisserie-label-claim.yml")
    assert concurrency["cancel-in-progress"] is False
    assert "github.event.issue.number" in concurrency["group"]
    assert "github.event.pull_request.number" in concurrency["group"]


def test_migration_lane_is_a_serial_writer_that_keeps_every_pending_pass() -> None:
    concurrency = _job_concurrency("factory-migration-lane-release.yml", "release-waiter")
    assert concurrency["cancel-in-progress"] is False
    assert concurrency["queue"] == "max"


def test_no_event_driven_lane_reintroduces_one_global_group() -> None:
    """Every caller keyed by an event uses an expression, not one shared string."""
    names = {
        "factory-check-projection.yml",
        "factory-fork-execution.yml",
        "factory-fork-persistence.yml",
        "factory-issue-pr-state-reconciler.yml",
        "factory-issue-wakeup.yml",
        "factory-pr-review-wakeup.yml",
        "factory-provenance-reconcile.yml",
        "fixed-model-pr-repair-guard.yml",
        "pr-agent-review.yml",
        "rotisserie-label-claim.yml",
    }
    for name in sorted(names):
        assert "${{" in str(_concurrency(name)["group"]), name


def _adopter(tmp_path: Path) -> Path:
    repo = tmp_path / "adopter"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    return repo


def test_install_renders_the_policy_and_is_idempotent(tmp_path: Path) -> None:
    repo = _adopter(tmp_path)
    install.install(repo, source="example/rotisserie", ref=REF)
    workflows = repo / ".github" / "workflows"
    rendered = yaml.safe_load((workflows / "factory-check-projection.yml").read_text())
    assert rendered["concurrency"]["cancel-in-progress"] is False
    first = {path.name: path.read_bytes() for path in workflows.glob("*.yml")}
    install.install(repo, source="example/rotisserie", ref=REF)
    second = {path.name: path.read_bytes() for path in workflows.glob("*.yml")}
    assert first == second
