"""Exact manual model must preserve existing lease and free Go constraints."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".github/scripts"))
from factory_opencode_go import GoCatalogError, choose

from tests.workflow_files import adopter_view
from tests.shell_split_support import entry_plus_modules


def test_opencode_accepts_go_and_zen_exact_routes():
    import factory_manual_model as manual

    assert manual.runtime_prefixes("opencode-free") == ("opencode-go/", "opencode/")
    assert manual.runtime_prefix("opencode-free") == "opencode-go/"
    manual.validate_model_syntax("opencode-free", "opencode-go/subq-savant-1.4-free")
    manual.validate_model_syntax("opencode-free", "opencode/subq-savant-1.4-free")
    with pytest.raises(manual.ManualModelUnavailable):
        manual.validate_model_syntax("opencode-free", "opencode/")
    with pytest.raises(manual.ManualModelUnavailable):
        manual.validate_model_syntax("opencode-free", "vercel/subquadratic/subq-savant-1.4")


def test_exact_selection_requires_the_requested_route_to_be_free(monkeypatch):
    import factory_manual_model as manual
    import factory_opencode_go

    zero = {
        "type": "chat",
        "capabilities": {"tools": {"supported": True}},
        "cost": {"text": {"input": {"price": 0}, "output": {"price": 0}}},
    }
    paid = {
        "type": "chat",
        "capabilities": {"tools": {"supported": True}},
        "cost": {"text": {"input": {"price": 1}, "output": {"price": 1}}},
    }
    monkeypatch.setattr(
        factory_opencode_go,
        "catalog",
        lambda: {
            "opencode-go": {"models": {"go-free": zero, "both-free": zero, "zen-free": paid}},
            "opencode": {"models": {"zen-free": zero, "both-free": zero, "go-free": paid}},
        },
    )
    for route in (
        "opencode-go/go-free",
        "opencode/zen-free",
        "opencode-go/both-free",
        "opencode/both-free",
    ):
        assert manual.select_exact("opencode-free", route, {})["runtime_model"] == route
    for route in ("opencode-go/zen-free", "opencode/go-free"):
        with pytest.raises(manual.ManualModelUnavailable, match="zero-price"):
            manual.select_exact("opencode-free", route, {})


def sample():
    zero = {"type": "chat", "capabilities": {"tools": {"supported": True}},
            "cost": {"text": {"input": {"price": 0}, "output": {"price": 0}}}}
    return {"opencode-go": {"models": {"hy4-flash-free": zero, "another-free": zero}}}


def test_exact_model_rejects_other_provider_and_model_cooldown():
    picked = choose(sample(), "1327811785100",
                    required_model="opencode-go/hy4-flash-free")
    assert picked["runtime_model"] == "opencode-go/hy4-flash-free"
    assert choose(
        sample(), "1327811785100", required_model="opencode-go/another-free"
    )["runtime_model"] == "opencode-go/another-free"
    with pytest.raises(GoCatalogError, match="cooling"):
        choose(sample(), "1327811785100", excluded={"hy4-flash-free"},
               required_model="opencode-go/hy4-flash-free")
    with pytest.raises(GoCatalogError, match="Unsupported"):
        choose(sample(), "1327811785100", required_model="opencode/another-free")


def test_target_only_claims_eligible_go_worker(monkeypatch):
    import factory_completion_controller as completion

    spec = importlib.util.spec_from_file_location(
        "factory_work_controller", ROOT / ".github/scripts/factory-work-controller.py"
    )
    assert spec and spec.loader
    controller = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "factory_work_controller", controller)
    spec.loader.exec_module(controller)
    monkeypatch.setattr(completion, "durable_factory_state", lambda: ({}, {}))
    monkeypatch.setattr(completion, "load_manifest_candidates", lambda: [])
    monkeypatch.setattr(completion, "capacity_report", lambda *_a, **_kw: {
        "executable_candidates": [
            {"worker": "1327811785100"}, {"worker": "1004230852000"},
        ]
    })
    monkeypatch.setattr(controller, "worker_sources", lambda: {
        "1327811785100": "opencode-free", "1004230852000": "nvidia",
    })
    calls = []
    monkeypatch.setattr(controller, "assign", lambda worker, **_kw: (
        calls.append(worker) or SimpleNamespace(kind="issue", number=123)
    ))
    monkeypatch.setattr(controller, "assignment_context",
                        lambda _c, worker: {"worker": worker, "claim_id": "synthetic"})
    emitted = []
    monkeypatch.setattr(controller, "run_gh", lambda args: emitted.append(args))
    result = controller.dispatch_target(
        "issue", 123, "implement", "opencode-go/hy4-flash-free"
    )
    assert result["status"] == "dispatched"
    assert result["worker"] == "1327811785100"
    assert calls == ["1327811785100"]
    assert "model=opencode-go/hy4-flash-free" in emitted[0]
    with pytest.raises(ValueError, match="Unsupported"):
        controller.dispatch_target("issue", 123, "implement", "opencode/paid")


def _target_controller(monkeypatch, stage_label, other_source="openrouter-free"):
    """Load the controller stubbed to record dispatch attempt order."""
    import factory_completion_controller as completion
    import factory_worker_slots

    openrouter = factory_worker_slots.worker_id(other_source, 0)
    opencode_go = factory_worker_slots.worker_id("opencode-free", 0)
    spec = importlib.util.spec_from_file_location(
        "factory_work_controller", ROOT / ".github/scripts/factory-work-controller.py"
    )
    assert spec and spec.loader
    controller = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "factory_work_controller", controller)
    spec.loader.exec_module(controller)
    monkeypatch.setattr(completion, "durable_factory_state", lambda: ({}, {}))
    monkeypatch.setattr(completion, "load_manifest_candidates", lambda: [])
    monkeypatch.setattr(completion, "capacity_report", lambda *_a, **_kw: {
        "executable_candidates": [{"worker": opencode_go}, {"worker": openrouter}],
    })
    monkeypatch.setattr(controller, "list_prs", lambda: [
        {"number": 7, "labels": [{"name": stage_label}]},
    ])
    calls = []
    candidate = SimpleNamespace(kind="pr", number=7, stage=stage_label, conflicted=False)
    monkeypatch.setattr(controller, "assign", lambda worker, **_kw: (
        calls.append(worker) or candidate
    ))
    monkeypatch.setattr(controller, "assignment_context",
                        lambda _c, worker: {"worker": worker})
    monkeypatch.setattr(controller, "run_gh", lambda args: None)
    if hasattr(controller, "factory_active_workers"):
        monkeypatch.setattr(controller.factory_active_workers, "note_dispatched",
                            lambda repo, worker: None)
    return controller, calls, openrouter, opencode_go


def test_review_action_tries_review_preferred_source_first(monkeypatch):
    controller, calls, _openrouter, opencode_go = _target_controller(
        monkeypatch, "factory:review"
    )
    result = controller.dispatch_target("pr", 7, "review")
    assert result["worker"] == opencode_go
    assert calls == [opencode_go]


def test_advance_to_review_stage_tries_review_preferred_source_first(monkeypatch):
    controller, calls, _openrouter, opencode_go = _target_controller(
        monkeypatch, "factory:review"
    )
    result = controller.dispatch_target("pr", 7, "advance")
    assert result["worker"] == opencode_go
    assert calls == [opencode_go]


@pytest.mark.parametrize("action,stage", [
    ("advance", "factory:ci"),
    ("ci-repair", "factory:ci"),
    ("review-findings", "factory:changes-requested"),
])
def test_non_review_targets_keep_pure_numeric_worker_order(monkeypatch, action, stage):
    controller, calls, openrouter, _opencode_go = _target_controller(monkeypatch, stage)
    result = controller.dispatch_target("pr", 7, action)
    assert result["worker"] == openrouter
    assert calls == [openrouter]


@pytest.mark.parametrize("action,stage", [
    ("advance", "factory:ci"),
    ("advance", "factory:changes-requested"),
    ("merge-conflict", "factory:ci"),
])
def test_non_review_targets_do_not_demote_preferred_source(monkeypatch, action, stage):
    # z-ai's namespace sorts after opencode-free numerically, so pure numeric
    # order tries the review-preferred worker first. An ungated preference
    # (preferred_role == '') would demote it last; pin numeric position.
    controller, calls, zai, opencode_go = _target_controller(
        monkeypatch, stage, "z-ai"
    )
    assert int(opencode_go) < int(zai)
    result = controller.dispatch_target("pr", 7, action)
    assert result["worker"] == opencode_go
    assert calls == [opencode_go]


def test_worker_delivery_role_reads_the_source_marker(monkeypatch):
    import dataclasses

    import factory_provider_registry
    import factory_work_policy
    import factory_worker_slots

    go_worker = factory_worker_slots.worker_id("opencode-free", 0)
    openrouter_worker = factory_worker_slots.worker_id("openrouter-free", 0)
    assert factory_work_policy.worker_delivery_role(go_worker) == "reviewer"
    assert factory_work_policy.worker_delivery_role(openrouter_worker) == ""
    assert factory_work_policy.worker_delivery_role("54") == ""
    # The provider-registry marker alone flips a source's role.
    spec = factory_provider_registry.PROVIDERS["nvidia"]
    monkeypatch.setitem(
        factory_provider_registry.PROVIDERS, "nvidia",
        dataclasses.replace(spec, review_preferred=True),
    )
    nvidia_worker = factory_worker_slots.worker_id("nvidia", 0)
    assert factory_work_policy.worker_delivery_role(nvidia_worker) == "reviewer"
    # Union semantics: the native-source marker alone also counts, even when
    # the registry spec for the same source says False (neither carrier wins).
    monkeypatch.setitem(factory_provider_registry.PROVIDERS, "nvidia", spec)
    monkeypatch.setattr(
        factory_worker_slots, "REVIEW_PREFERRED_SOURCES", frozenset({"nvidia"})
    )
    assert factory_worker_slots.source_review_preferred("nvidia") is True
    assert factory_work_policy.worker_delivery_role(nvidia_worker) == "reviewer"
    assert factory_work_policy.preferred_dispatch_role("pr", "advance", "factory:review") == "reviewer"
    assert factory_work_policy.preferred_dispatch_role("pr", "advance", "factory:ci") == ""
    assert factory_work_policy.preferred_dispatch_role("issue", "implement", None) == "starter"


def test_model_choice_is_end_to_end_and_never_falls_back():
    dispatch = adopter_view("fixed-model-factory-dispatch.yml")
    entry = adopter_view("free-model-factory-entry.yml")
    runner = adopter_view("free-model-factory-run.yml")
    runner += (ROOT / ".github/scripts/free-model-factory-select-candidate.sh").read_text()
    worker = entry_plus_modules(ROOT / ".github/scripts/free-model-factory-worker.sh", "free-model-factory-worker")
    assert "Exact runtime provider/model ID" in dispatch
    assert "dispatch-next" in dispatch
    assert '--model "$REQUESTED_MODEL"' in dispatch
    assert 'model: ${{ inputs.model }}' in entry
    assert 'REQUESTED_MODEL: ${{ inputs.model ||' in runner
    assert "--required-model" in runner
    assert "Exact requested model could not be selected; no provider fallback" in runner
    assert 'FACTORY_EXACT_MODEL: ${{ inputs.model ||' in runner
    assert "Explicit operator provider/model selection" in worker
    runner += (ROOT / ".github/scripts/free-model-factory-validate-assignment.sh").read_text()
    assert "factory-work-controller.py validate-assignment" in runner
