"""7448 deny/approve-preserve invariants (split from test_factory_review_gate.py for size cap)."""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
from pytest import MonkeyPatch

# Load helpers from the main review-gate test module without duplicating them.
_HELPERS = Path(__file__).with_name("test_factory_review_gate.py")
_spec = importlib.util.spec_from_file_location("_factory_review_gate_helpers", _HELPERS)
_helpers = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(_helpers)

load_review_controller = _helpers.load_review_controller
pr_payload = _helpers.pr_payload
wire_controller = _helpers.wire_controller
producer_contribution = _helpers.producer_contribution
REVIEWED_HEAD = _helpers.REVIEWED_HEAD

pytestmark = pytest.mark.usefixtures("passthrough_line_review")


def test_non_delivery_retry_never_promotes_semantic_approval(
    monkeypatch: MonkeyPatch,
) -> None:
    """Transient non-delivery read requires fresh review (legacy transition)."""
    module = load_review_controller()
    payload = pr_payload(worker="17", branch_worker="43")
    transitions, posted, _commands = wire_controller(
        monkeypatch, module, [payload], comments=producer_contribution(),
    )
    monkeypatch.setattr(module, "implementation_delivery_gate", lambda *_args: {
        "decision": "retry", "reason": "no executable delivery verified",
    })
    result = module.handle_review(
        worker="17", pr_number=1390, verdict="approve",
        reviewed_head=REVIEWED_HEAD, review_log="/tmp/model.log",
    )
    assert result["status"] == "implementation-evidence-required"
    assert transitions[-1]["pr_stage"] == "factory:review"
    assert "no executable delivery verified" in str(posted[-1]["note"])


def test_non_delivery_deny_preserves_approved_head_no_findings(
    monkeypatch: MonkeyPatch,
) -> None:
    """7448: deny + formal APPROVE with no blocking findings preserves owner/labels."""
    module = load_review_controller()
    payload = pr_payload(worker="17", branch_worker="43")
    transitions, posted, _commands = wire_controller(
        monkeypatch, module, [payload], comments=producer_contribution(),
    )
    monkeypatch.setattr(module, "implementation_delivery_gate", lambda *_args: {
        "decision": "deny", "reason": "no executable delivery verified",
    })
    monkeypatch.setattr(module, "formal_head_approval", lambda *_a, **_kw: True)
    monkeypatch.setattr(module, "current_head_review_gate", lambda *_a, **_kw: {"decision": "pass"})
    result = module.handle_review(
        worker="17", pr_number=1390, verdict="approve",
        reviewed_head=REVIEWED_HEAD, review_log="/tmp/model.log",
    )
    assert result["status"] == "approved-delivery-deny-preserved"
    assert result["head"] == REVIEWED_HEAD
    assert transitions == []
    assert posted == []


def test_non_delivery_deny_without_approval_uses_legacy_transition(
    monkeypatch: MonkeyPatch,
) -> None:
    """7448: deny without formal APPROVE keeps legacy implementation-evidence transition."""
    module = load_review_controller()
    payload = pr_payload(worker="17", branch_worker="43")
    transitions, posted, _commands = wire_controller(
        monkeypatch, module, [payload], comments=producer_contribution(),
    )
    monkeypatch.setattr(module, "implementation_delivery_gate", lambda *_args: {
        "decision": "deny", "reason": "no executable delivery verified",
    })
    monkeypatch.setattr(module, "formal_head_approval", lambda *_a, **_kw: False)
    monkeypatch.setattr(module, "current_head_review_gate", lambda *_a, **_kw: {"decision": "pass"})
    result = module.handle_review(
        worker="17", pr_number=1390, verdict="approve",
        reviewed_head=REVIEWED_HEAD, review_log="/tmp/model.log",
    )
    assert result["status"] == "implementation-evidence-required"
    assert transitions[-1]["pr_stage"] == "factory:changes-requested"
    assert "no executable delivery verified" in str(posted[-1]["note"])
