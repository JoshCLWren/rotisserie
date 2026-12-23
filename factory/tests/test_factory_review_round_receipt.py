"""The real controller records a non-authoritative blocked round on its reviewed head."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / ".github" / "scripts"
sys.path.insert(0, str(SCRIPTS))


def controller() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "factory_review_round_controller", SCRIPTS / "factory-review-controller.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("stale", [False, True])
def test_real_controller_publishes_non_authoritative_blocked_receipt(
    monkeypatch: pytest.MonkeyPatch, stale: bool,
) -> None:
    module = controller()
    messages: list[str] = []
    monkeypatch.setattr(module, "run_gh", lambda args: messages.append(args[-1]))
    monkeypatch.setattr(module, "transition_pr_and_linked_issue", lambda **kwargs: None)
    reviewed = "a" * 40
    current = "b" * 40 if stale else reviewed
    reason = (
        "Verdict ignored because the reviewed checkout no longer matches current head."
        if stale else "Blocked: trusted controller provenance could not be recorded."
    )
    status = "stale-head" if stale else "provenance-infrastructure-blocked"

    # The real controller handles an unsuccessful review and emits the actual
    # GitHub comment; the transport and label transition alone are faked.
    if stale:
        monkeypatch.setattr(module, "pr_json", lambda pr: {
            "headRefName": "factory/99-7-opencode-free", "headRefOid": current,
        })
        monkeypatch.setattr(module, "validate_review_lease", lambda *args: None)
        monkeypatch.setattr(module, "review_excerpt", lambda *args, **kwargs: "fixture diagnostic")
        result = module.handle_review(
            pr_number=5, worker="42", verdict="approve", reviewed_head=reviewed, review_log=None,
        )
        reason = f"Verdict ignored because the reviewed checkout {reviewed} no longer"
    else:
        result = module.return_to_review(
            pr_number=5, branch="factory/99-7-opencode-free", worker="42",
            reviewer="42", verdict="not-ready", excerpt="fixture diagnostic",
            note=reason, status=status, head=current, producer="99",
        )
    assert result["head"] == current
    assert len(messages) == 1
    body = messages[0]
    assert body.startswith("### Factory semantic review · Factory 42 · NOT-READY\n\n")
    assert f"pr-5:head-{reviewed}:reviewer-42:status-{status} -->" in body
    if stale:
        assert f"head-{current}:reviewer-42" not in body
    assert reason in body
    assert module.parse_review_marker(body.partition("\n")[0]) is None
