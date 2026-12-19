"""One current-commit authority for approval labels and merge eligibility."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

from pytest import MonkeyPatch

SCRIPTS = Path(__file__).resolve().parents[1] / ".github" / "scripts"
sys.path.insert(0, str(SCRIPTS))

HEAD = "a" * 40


def load_controller():
    spec = importlib.util.spec_from_file_location(
        "factory_review_controller_single_authority",
        SCRIPTS / "factory-review-controller.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def wire(
    monkeypatch: MonkeyPatch,
    controller,
    mechanical: dict[str, str],
    *,
    labels: list[str] | None = None,
) -> list[tuple[object, ...]]:
    labels = labels or [
        "factory",
        "factory:unowned",
        "factory:ready",
        "factory:approved",
    ]
    writes: list[tuple[object, ...]] = []
    monkeypatch.setattr(
        controller,
        "pr_json",
        lambda _pr: {
            "state": "OPEN",
            "isDraft": False,
            "headRefOid": HEAD,
            "headRefName": "factory/43-9-x",
            "body": "Worker: opencode-free-model-factory-43",
            "labels": [{"name": name} for name in labels],
        },
    )
    monkeypatch.setattr(controller, "outside_claim", lambda *_args: None)
    monkeypatch.setattr(controller, "formal_head_approval", lambda *_args: True)
    monkeypatch.setattr(controller, "review_comment_bodies", lambda _pr: [])
    monkeypatch.setattr(controller, "model_comment_bodies", lambda _pr: [])
    monkeypatch.setattr(
        controller,
        "_carry",
        SimpleNamespace(approval=lambda *_args, **_kwargs: ({"17"}, None)),
    )
    monkeypatch.setattr(
        controller, "provenance_for_head", lambda **_kwargs: ({"43"}, True)
    )
    monkeypatch.setattr(
        controller,
        "review_eligibility",
        lambda *_args, **_kwargs: SimpleNamespace(
            eligible=True, cleared_agents=(), reason="eligible"
        ),
    )
    monkeypatch.setattr(controller, "head_has_authorized_approval", lambda **_kwargs: True)
    monkeypatch.setattr(
        controller,
        "mechanical_merge_gate",
        lambda _pr, _head, **_kwargs: mechanical,
    )
    monkeypatch.setattr(
        controller,
        "replace_factory_labels",
        lambda number, owner, stage: writes.append((number, owner, stage)),
    )
    monkeypatch.setattr(controller, "linked_issue_for_pr", lambda *_args: None)
    return writes


def test_missing_acceptance_denies_and_demotes_approved_ready(monkeypatch: MonkeyPatch) -> None:
    controller = load_controller()
    reason = "no valid current-head, current-issue acceptance attestation"
    writes = wire(monkeypatch, controller, {"decision": "deny", "reason": reason})

    result = controller.authorize_ready(1)

    assert result["authorized"] is False
    assert result["decision"] == "deny"
    assert result["reason"] == reason
    assert writes == [(1, "factory:unowned", "factory:review")]


def test_retryable_mechanical_gate_does_not_demote(monkeypatch: MonkeyPatch) -> None:
    controller = load_controller()
    writes = wire(
        monkeypatch,
        controller,
        {"decision": "retry", "reason": "required checks are pending"},
    )

    result = controller.authorize_ready(1)

    assert result["authorized"] is False
    assert result["decision"] == "retry"
    assert writes == []


def test_pass_authorizes_only_after_mechanical_gate(monkeypatch: MonkeyPatch) -> None:
    controller = load_controller()
    writes = wire(
        monkeypatch,
        controller,
        {"decision": "pass", "reason": "all mechanical gates on the current commit passed"},
    )

    result = controller.authorize_ready(1)

    assert result["authorized"] is True
    assert result["decision"] == "pass"
    assert result["cross_model_review"] is True
    assert writes == []


def test_stage_change_clears_approval_label(monkeypatch: MonkeyPatch) -> None:
    controller = load_controller()
    writes: list[object] = []
    monkeypatch.setattr(
        controller,
        "target_json",
        lambda _number: {
            "body": "",
            "labels": ["factory", "factory:unowned", "factory:ready", "factory:approved"],
        },
    )
    monkeypatch.setattr(
        controller,
        "run_gh",
        lambda _args, *, input_json=None: writes.append(input_json),
    )

    controller.replace_factory_labels(1, "factory:unowned", "factory:review")

    assert writes and "factory:approved" not in writes[0]["labels"]
