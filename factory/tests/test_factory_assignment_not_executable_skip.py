"""A leased PR that stops being executable is a clean skip, never a crash.

Dispatch leases from a snapshot. Between that write and trusted validation the
PR can start CI, gain a conflict, or move stage, so ``validate_assignment`` must
report ``kind: none`` instead of raising a ValueError that the crash tracker
reports as a control failure (comic-pile run 48915090357).
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / '.github/scripts'))


def load_controller(monkeypatch, name):
    spec = importlib.util.spec_from_file_location(
        name, ROOT / '.github/scripts/factory-work-controller.py'
    )
    assert spec and spec.loader
    controller = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, controller)
    spec.loader.exec_module(controller)
    return controller


def _context():
    return {
        'worker': '9', 'kind': 'pr', 'number': 77, 'claim_id': 'c',
        'stage': 'factory:review', 'head': 'a' * 40, 'branch': 'factory/9-x',
    }


def _pin_live_pr(monkeypatch, controller):
    monkeypatch.setattr(controller, '_active_claim', lambda *a: ('c', [77]))
    monkeypatch.setattr(controller, 'target_json', lambda n: {
        'state': 'open', 'labels': [{'name': 'factory:9'}, {'name': 'factory:review'}],
    })
    monkeypatch.setattr(controller, 'live_pr_state', lambda n: {
        'head': {'sha': 'a' * 40, 'ref': 'factory/9-x'},
        'labels': [{'name': 'factory:9'}, {'name': 'factory:review'}],
        'mergeable': True,
    })


def test_waiting_pr_returns_a_skip_instead_of_raising(monkeypatch):
    controller = load_controller(monkeypatch, 'factory_controller_not_executable')
    _pin_live_pr(monkeypatch, controller)
    monkeypatch.setattr(controller.factory_quick_checks, 'review_ci_receipt', lambda *a: None)
    monkeypatch.setattr(controller, 'operator_forced_claim', lambda *a: False)

    result = controller.validate_assignment('9', json.dumps(_context()))

    assert result['kind'] == 'none'
    assert result['reason'] == 'assignment_not_executable'
    assert result['number'] == 77
    assert 'required CI is not proven green' in str(result['detail'])


def test_operator_forced_claim_cannot_bypass_source_review_ci(monkeypatch):
    controller = load_controller(monkeypatch, 'factory_controller_not_executable_forced')
    _pin_live_pr(monkeypatch, controller)
    monkeypatch.setattr(controller.factory_quick_checks, 'review_ci_receipt', lambda *a: None)
    monkeypatch.setattr(controller, 'operator_forced_claim', lambda *a: True)
    context = {**_context(), 'review_ci': {'state': 'passed'}}

    assert controller.validate_assignment('9', json.dumps(context))['kind'] == 'none'


def test_expired_claim_is_a_skip_not_a_crash(monkeypatch):
    """A lease replaced between dispatch and validation must not become a control failure."""
    controller = load_controller(monkeypatch, 'factory_controller_claim_expired')
    _pin_live_pr(monkeypatch, controller)
    monkeypatch.setattr(controller, '_active_claim', lambda *a: ('other', [77]))
    monkeypatch.setattr(controller, 'candidate_is_live_executable', lambda _c: True)
    monkeypatch.setattr(controller, 'operator_forced_claim', lambda *a: False)

    result = controller.validate_assignment('9', json.dumps(_context()))

    assert result['kind'] == 'none'
    assert result['reason'] == 'assignment_not_executable'
    assert 'claim expired or was replaced' in str(result['detail'])


def test_head_moved_is_a_skip_not_a_crash(monkeypatch):
    """A repair lane pushing during review moves the head; skip, never crash the drain."""
    controller = load_controller(monkeypatch, 'factory_controller_head_moved')
    _pin_live_pr(monkeypatch, controller)
    monkeypatch.setattr(controller, 'live_pr_state', lambda n: {
        'head': {'sha': 'b' * 40, 'ref': 'factory/9-x'},
        'labels': [{'name': 'factory:9'}, {'name': 'factory:review'}],
        'mergeable': True,
    })
    monkeypatch.setattr(controller, 'candidate_is_live_executable', lambda _c: True)
    monkeypatch.setattr(controller, 'operator_forced_claim', lambda *a: False)

    result = controller.validate_assignment('9', json.dumps(_context()))

    assert result['kind'] == 'none'
    assert result['reason'] == 'assignment_not_executable'
    assert result['number'] == 77
    assert 'head moved' in str(result['detail'])


def test_stage_changed_is_a_skip_not_a_crash(monkeypatch):
    controller = load_controller(monkeypatch, 'factory_controller_stage_changed')
    _pin_live_pr(monkeypatch, controller)
    monkeypatch.setattr(controller, 'live_pr_state', lambda n: {
        'head': {'sha': 'a' * 40, 'ref': 'factory/9-x'},
        'labels': [{'name': 'factory:9'}, {'name': 'factory:changes-requested'}],
        'mergeable': True,
    })
    monkeypatch.setattr(controller, 'candidate_is_live_executable', lambda _c: True)
    monkeypatch.setattr(controller, 'operator_forced_claim', lambda *a: False)

    result = controller.validate_assignment('9', json.dumps(_context()))

    assert result['kind'] == 'none'
    assert result['reason'] == 'assignment_not_executable'
    assert result['number'] == 77
    assert 'stage changed' in str(result['detail'])


def test_target_no_longer_owned_is_a_skip_not_a_crash(monkeypatch):
    controller = load_controller(monkeypatch, 'factory_controller_target_unowned')
    _pin_live_pr(monkeypatch, controller)
    monkeypatch.setattr(controller, 'target_json', lambda n: {
        'state': 'open', 'labels': [{'name': 'factory:other'}],
    })
    monkeypatch.setattr(controller, 'candidate_is_live_executable', lambda _c: True)
    monkeypatch.setattr(controller, 'operator_forced_claim', lambda *a: False)

    result = controller.validate_assignment('9', json.dumps(_context()))

    assert result['kind'] == 'none'
    assert result['reason'] == 'assignment_not_executable'
    assert result['number'] == 77
    assert 'no longer owned' in str(result['detail'])


def test_malformed_context_still_raises(monkeypatch):
    controller = load_controller(monkeypatch, 'factory_controller_malformed')
    _pin_live_pr(monkeypatch, controller)
    context = _context()
    with pytest.raises(ValueError, match='worker mismatch'):
        controller.validate_assignment('other', json.dumps(context))
    with pytest.raises(ValueError, match='Invalid assignment target'):
        controller.validate_assignment('9', json.dumps({**context, 'kind': 'branch'}))


def test_matching_head_and_stage_returns_full_assignment(monkeypatch):
    controller = load_controller(monkeypatch, 'factory_controller_matching')
    _pin_live_pr(monkeypatch, controller)
    receipt = {'repo': controller.REPO, 'pr': 77, 'head': 'a' * 40, 'state': 'passed'}
    monkeypatch.setattr(controller.factory_quick_checks, 'review_ci_receipt', lambda *a: receipt)
    context = {**_context(), 'review_ci': {'state': 'fake'}}

    result = controller.validate_assignment('9', json.dumps(context))

    assert result == _context() | {'review_ci': receipt, 'lease_verdict': 'clear'}


def test_workflow_releases_and_skips_without_starting_a_model():
    reusable = (ROOT.parent / '.github/workflows/free-model-factory-run.yml').read_text()
    assert 'value: ${{ jobs.validate_assignment.outputs.skip }}' in reusable
    assert 'skip: ${{ steps.prepare.outputs.skip }}' in reusable
    reusable += (ROOT / ".github/scripts/free-model-factory-validate-assignment.sh").read_text()
    assert ".kind // empty" in reusable
    assert 'echo "skip=true" >> "$GITHUB_OUTPUT"' in reusable
    assert "if: ${{ needs.validate_assignment.outputs.skip != 'true' }}" in reusable
    assert "if: ${{ fromJSON(inputs.assignment || '{}').action != 'verify' && steps.prepare.outputs.skip != 'true' }}" in reusable

    entry = (ROOT.parent / '.github/workflows/free-model-factory-entry.yml').read_text()
    assert "needs.run.outputs.skip == 'true'" in entry
    assert 'outcome_class: "no_work"' in entry
