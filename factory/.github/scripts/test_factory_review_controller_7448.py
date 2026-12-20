from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

pytestmark = pytest.mark.usefixtures("passthrough_line_review")
_spec = importlib.util.spec_from_file_location("tfrc", Path(__file__).parent / "test_factory_review_controller.py")
_t = importlib.util.module_from_spec(_spec)
assert _spec and _spec.loader
_spec.loader.exec_module(_t)
load_controller = _t.load_controller
configure_review_handoff = _t.configure_review_handoff
HEAD = _t.HEAD


def test_approve_delivery_deny_preserves_owner_only_for_approve_no_findings(monkeypatch):
    c = load_controller()
    base = configure_review_handoff(monkeypatch, c)
    monkeypatch.setattr(c, "implementation_delivery_gate", lambda *_a: {"decision": "deny", "reason": "test-only diff; no product source changed"})
    ev = []
    monkeypatch.setattr(c, "post_review_comment", lambda **kw: ev.append("comment"))
    monkeypatch.setattr(c, "transition_pr_and_linked_issue", lambda **kw: ev.append("transition"))

    monkeypatch.setattr(c, "formal_head_approval", lambda *_a, **_k: True)
    monkeypatch.setattr(c, "current_head_review_gate", lambda *_a, **_k: {"decision": "pass", "reason": "ok"})
    r = c.handle_review(**base)
    assert (r["status"], r["head"], ev) == ("approved-delivery-deny-preserved", HEAD, [])

    monkeypatch.setattr(c, "formal_head_approval", lambda *_a, **_k: False)  # approve absent
    ev.clear()
    r = c.handle_review(**base)
    assert (r["status"], "transition" in ev) == ("implementation-evidence-required", True)

    monkeypatch.setattr(c, "formal_head_approval", lambda *_a, **_k: True)  # CR/findings
    monkeypatch.setattr(c, "current_head_review_gate", lambda *_a, **_k: {"decision": "deny", "reason": "current head has CHANGES_REQUESTED"})
    ev.clear()
    r = c.handle_review(**base)
    assert (r["status"], "transition" in ev) == ("implementation-evidence-required", True)
