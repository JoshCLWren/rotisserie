"""Batch merge drain probe/CLI: polling, cleanup, and workflow contract.

Split from test_factory_merge_batch.py to respect the 500-line file cap.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest
from tests.workflow_files import adopter_view

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / ".github" / "scripts"
SCRIPT = SCRIPTS / "factory_merge_batch.py"
SHA = "a" * 40


def load_module() -> ModuleType:
    sys.path.insert(0, str(SCRIPTS))
    spec = importlib.util.spec_from_file_location("factory_merge_batch", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve their module by name
    spec.loader.exec_module(module)
    return module


MODULE = load_module()


def cand(pr: int, *labels: str) -> object:
    return MODULE.Candidate(pr=pr, head=f"{pr:040d}", labels=tuple(labels))


def batch(*prs: int) -> list[object]:
    return [cand(pr) for pr in prs]


# --- probe polling -------------------------------------------------------------


def _built(conflict_at: int | None = None) -> object:
    return MODULE.Built(sha="c" * 40, branch="factory-drain-batch/x", conflict_at=conflict_at)


def test_probe_polls_until_green_and_refreshes_claim(tmp_path: Path) -> None:
    states = iter(["pending", "pending", "green"])
    calls: list[str] = []
    result = MODULE.probe_prefix(
        tmp_path,
        "o/r",
        SHA,
        batch(1, 2),
        "run",
        timeout=60,
        interval=0,
        claim_sha=SHA,
        claim_pr=1,
        build_fn=lambda *a: _built(),
        dispatch_fn=lambda *a: calls.append("dispatch") or [],
        refresh_fn=lambda *a: calls.append("refresh") or True,
        evaluate_fn=lambda repo, sha: {"state": next(states)},
        delete_fn=lambda *a: calls.append("delete"),
        sleep_fn=lambda s: None,
    )
    assert result.state == "green" and result.prefix_len == 2
    assert calls[0] == "dispatch" and calls[-1] == "delete"
    assert calls.count("refresh") == 3


def test_probe_timeout_is_inconclusive_never_green(tmp_path: Path) -> None:
    ticks = iter([0.0, 10_000.0])
    result = MODULE.probe_prefix(
        tmp_path,
        "o/r",
        SHA,
        batch(1, 2),
        "run",
        timeout=60,
        interval=0,
        build_fn=lambda *a: _built(),
        dispatch_fn=lambda *a: [],
        evaluate_fn=lambda repo, sha: {"state": "pending"},
        delete_fn=lambda *a: None,
        sleep_fn=lambda s: None,
        monotonic_fn=lambda: next(ticks),
    )
    assert result.state == "timeout"


def test_probe_conflict_reports_candidate_without_dispatch(tmp_path: Path) -> None:
    dispatched: list[object] = []
    result = MODULE.probe_prefix(
        tmp_path,
        "o/r",
        SHA,
        batch(1, 2, 3),
        "run",
        timeout=60,
        interval=0,
        build_fn=lambda *a: _built(conflict_at=2),
        dispatch_fn=lambda *a: dispatched.append(1) or [],
        delete_fn=lambda *a: None,
    )
    assert result.state == "conflict" and result.prefix_len == 2
    assert dispatched == []


def test_probe_claim_loss_is_error_not_green(tmp_path: Path) -> None:
    result = MODULE.probe_prefix(
        tmp_path,
        "o/r",
        SHA,
        batch(1, 2),
        "run",
        timeout=60,
        interval=0,
        claim_sha=SHA,
        claim_pr=1,
        build_fn=lambda *a: _built(),
        dispatch_fn=lambda *a: [],
        refresh_fn=lambda *a: False,
        evaluate_fn=lambda repo, sha: {"state": "green"},
        delete_fn=lambda *a: None,
    )
    assert result.state == "error"


def test_refresh_claim_renews_in_place_instead_of_releasing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A concurrent drain in the release/acquire gap must not abort the probe."""
    probe = sys.modules["factory_merge_probe"]
    held = {"owner": "self"}

    def read_claim(repo: str, sha: str) -> dict[str, str]:
        return {
            "created": "2977-01-15T08:00:00+00:00",
            "message": "factory merge claim: pr=1 run=7",
        }

    def release_claim(repo: str, sha: str) -> bool:
        held["owner"] = "other"  # the gap: another drain takes it
        return True

    def acquire_claim(repo: str, sha: str, pr: int) -> bool:
        if held["owner"] != "none":
            return False
        held["owner"] = "self"
        return True

    def renew_claim(repo: str, sha: str, pr: int) -> bool:
        return held["owner"] == "self"

    monkeypatch.setattr(probe.mh, "read_claim", read_claim)
    monkeypatch.setattr(probe.mh, "release_claim", release_claim)
    monkeypatch.setattr(probe.mh, "acquire_claim", acquire_claim)
    monkeypatch.setattr(probe.mh, "renew_claim", renew_claim)
    assert probe.refresh_claim("o/r", SHA, 1) is True
    assert held["owner"] == "self"


def test_probe_waits_for_a_green_preview_across_claim_renewals(tmp_path: Path) -> None:
    """A still-running merge-preview CI is polled to its verdict, not abandoned."""
    states = iter(["pending", "pending", "pending", "pending", "pending", "green"])
    renewals: list[int] = []
    result = MODULE.probe_prefix(
        tmp_path,
        "o/r",
        SHA,
        batch(1, 2),
        "run",
        timeout=600,
        interval=0,
        claim_sha=SHA,
        claim_pr=1,
        build_fn=lambda *a: _built(),
        dispatch_fn=lambda *a: [],
        refresh_fn=lambda *a: renewals.append(1) or True,
        evaluate_fn=lambda repo, sha: {"state": next(states)},
        delete_fn=lambda *a: None,
        sleep_fn=lambda s: None,
    )
    assert result.state == "green" and result.prefix_len == 2
    assert len(renewals) == 6


def test_delete_branch_surfaces_real_failures_but_not_already_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    probe = sys.modules["factory_merge_probe"]

    def fake_git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        if args[:1] == ("push",):
            return subprocess.CompletedProcess(
                list(args), 1, "", "remote: permission denied\nerror: failed to delete"
            )
        return subprocess.CompletedProcess(list(args), 1, "", "error: branch 'x' not found")

    monkeypatch.setattr(probe, "_git", fake_git)
    failures = MODULE.delete_branch(tmp_path, "factory-drain-batch/x")
    assert (
        failures and "factory-drain-batch/x" in failures[0] and "permission denied" in failures[-1]
    )

    def absent_git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        text = "remote ref does not exist" if args[:1] == ("push",) else "branch not found"
        return subprocess.CompletedProcess(list(args), 1, "", text)

    monkeypatch.setattr(probe, "_git", absent_git)
    assert MODULE.delete_branch(tmp_path, "factory-drain-batch/x") == []


def test_probe_surfaces_synthetic_branch_cleanup_failure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    result = MODULE.probe_prefix(
        tmp_path,
        "o/r",
        SHA,
        batch(1, 2),
        "run",
        timeout=60,
        interval=0,
        build_fn=lambda *a: _built(),
        dispatch_fn=lambda *a: [],
        evaluate_fn=lambda repo, sha: {"state": "green"},
        delete_fn=lambda *a: ["could not delete synthetic branch: denied"],
        sleep_fn=lambda s: None,
    )
    assert result.state == "green"  # verdict stands; cleanup failure is surfaced, not hidden
    assert "denied" in capsys.readouterr().err


# --- CLI round trip ------------------------------------------------------------


def test_cli_plan_next_probe_record_round_trip(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    candidates = tmp_path / "candidates.tsv"
    candidates.write_text("1\th1\tfactory:ready\n2\th2\tfactory:ready\n", encoding="utf-8")
    assert (
        MODULE.main(
            ["plan", "--candidates", str(candidates), "--main-state", "green", "--batch-size", "5"]
        )
        == 0
    )
    plan = json.loads(capsys.readouterr().out)
    assert [row["pr"] for row in plan["batch"]] == [1, 2]
    batch_file = tmp_path / "batch.json"
    batch_file.write_text(json.dumps(plan), encoding="utf-8")
    results = tmp_path / "results.json"
    results.write_text("[]", encoding="utf-8")
    assert MODULE.main(["next", "--batch", str(batch_file), "--results", str(results)]) == 0
    assert json.loads(capsys.readouterr().out)["prefix_len"] == 2
    MODULE._append_result(results, MODULE.ProbeResult(prefix_len=2, state="green"))
    assert MODULE.main(["next", "--batch", str(batch_file), "--results", str(results)]) == 0
    landed = json.loads(capsys.readouterr().out)
    assert landed["action"] == "land" and landed["landed_prefix_len"] == 2


# --- workflow contract ---------------------------------------------------------


def test_drain_wires_batch_planner_probe_and_cas_landing() -> None:
    drain = adopter_view("factory-ready-merge-drain.yml")
    for needle in (
        '"$batch_script" plan',
        '"$batch_script" next',
        '"$batch_script" probe',
        '"$batch_script" step',
        "factory_merge_batch.py",
        "attempt_exact_head_merge",
        "--match-head-commit",
    ):
        assert needle in drain, needle
    landing = drain[drain.index("Batch landing:") : drain.index("One verification dispatch")]
    assert landing.index('"$batch_script" step') < landing.index('attempt_exact_head_merge "$pr"')
    # No per-merge verification dispatch inside the landing loop: exactly
    # the single-candidate finish_merge and the one batch-end dispatch.
    assert "after-merge" not in landing
    assert drain.count("after-merge --repo") == 2
    # Candidate checks are defined before the merge attempt (gate first).
    assert drain.index("authorized --pr") < drain.index('gh pr merge "$pr"')
    assert drain.index("gates --pr") < drain.index('gh pr merge "$pr"')
