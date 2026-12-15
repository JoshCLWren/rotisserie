"""Evidence-only runs emit the canonical terminal lines log readers classify."""

from __future__ import annotations

import importlib.util
import json
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import factory_verification_controller as controller

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / ".github" / "scripts"
HEAD = "a" * 40
ASSIGNMENT = {"kind": "issue", "number": 5955, "action": "verify", "head": HEAD}


@pytest.fixture(scope="module")
def work_controller() -> types.ModuleType:
    spec = importlib.util.spec_from_file_location(
        "factory_work_controller_verification", SCRIPTS / "factory-work-controller.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    ("status", "verdict", "outcome_class", "exit_code"),
    [
        ("verified", "evidence_verified", "success", 0),
        ("implementation-required", "work_completed", "success", 0),
        ("capability-blocked", "failed", "environment_failure", 1),
        ("unverified", "failed", "work_failure", 1),
    ],
)
def test_main_emits_canonical_outcome_lines(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    status: str,
    verdict: str,
    outcome_class: str,
    exit_code: int,
) -> None:
    monkeypatch.setattr(controller, "repository", lambda: "example/repo")
    monkeypatch.setattr(
        controller,
        "execute",
        lambda *_args: {"status": status, "reason": "observed at the revision"},
    )
    monkeypatch.setenv("INPUT_ASSIGNMENT", json.dumps(ASSIGNMENT))
    monkeypatch.setenv("INPUT_WORKER", "17")
    monkeypatch.setenv("GITHUB_RUN_ID", "900")
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)

    assert controller.main() == exit_code

    lines = capsys.readouterr().out.splitlines()
    assert f"[factory-outcome] {verdict}: Evidence-only verification {status}" in lines[1]
    assert "issue #5955" in lines[1]
    recorded = json.loads(lines[2].removeprefix("[factory-outcome-class] "))
    assert recorded == {
        "class": outcome_class,
        "infra": False,
        "head": HEAD,
        "source": "",
        "model": "",
        "target": "issue:5955",
        "kind": "verify",
        "selection": "",
    }


def test_outcome_lines_never_claim_a_pr() -> None:
    line, _detail = controller._outcome_lines(
        ASSIGNMENT, {"status": "verified", "reason": "all criteria verified"}
    )
    assert "PR #" not in line
    assert "merge" not in line.lower()


def _dispatch_target(
    work_controller: types.ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    assignment_action: str | None,
) -> dict[str, Any]:
    import factory_completion_controller as completion

    monkeypatch.setattr(completion, "durable_factory_state", lambda: ({}, {}))
    monkeypatch.setattr(completion, "load_manifest_candidates", lambda: [])
    monkeypatch.setattr(
        completion,
        "capacity_report",
        lambda *_a, **_kw: {"executable_candidates": [{"worker": "1000000000001"}]},
    )
    monkeypatch.setattr(
        work_controller, "worker_sources", lambda: {"1000000000001": "opencode-free"}
    )
    monkeypatch.setattr(
        work_controller,
        "assign",
        lambda *_a, **_kw: SimpleNamespace(
            kind="issue", number=5955, stage="factory:building", conflicted=False
        ),
    )

    def assignment_context(candidate: Any, worker: str) -> dict[str, Any]:
        context: dict[str, Any] = {
            "worker": worker, "claim_id": "synthetic", "kind": candidate.kind,
            "number": candidate.number,
        }
        if assignment_action is not None:
            context["action"] = assignment_action
        return context

    monkeypatch.setattr(work_controller, "assignment_context", assignment_context)
    monkeypatch.setattr(work_controller, "run_gh", lambda _argv: None)
    monkeypatch.setattr(
        work_controller.factory_active_workers, "record_dispatch", lambda *_a, **_kw: None
    )
    return work_controller.dispatch_target("issue", 5955, "advance")


def test_dispatch_target_names_the_verify_action_it_launched(
    work_controller: types.ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A targeted evidence-only dispatch must not read back as implementation."""
    result = _dispatch_target(work_controller, monkeypatch, "verify")
    assert result["status"] == "dispatched"
    assert result["action"] == "verify"


def test_dispatch_target_issue_default_stays_implement(
    work_controller: types.ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = _dispatch_target(work_controller, monkeypatch, None)
    assert result["action"] == "implement"
