"""An owned PR without a stage label must yield a valid exact scope, and a
bad scope must skip that one item rather than crash the dispatcher pass."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / '.github/scripts'))
HEAD = 'a' * 40


def _controller(monkeypatch):
    spec = importlib.util.spec_from_file_location(
        'factory_work_controller', ROOT / '.github/scripts/factory-work-controller.py')
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, 'factory_work_controller', mod)
    spec.loader.exec_module(mod)
    return mod


def _live(labels):
    return {'labels': [{'name': n} for n in labels], 'head': {'sha': HEAD, 'ref': 'feat/x'}}


def test_unstaged_conflicted_pr_gets_building_stage_and_attests(monkeypatch):
    c = _controller(monkeypatch)
    monkeypatch.setattr(c, '_active_claim', lambda w, n, claim_id='': ('claim-1', [n]))
    monkeypatch.setattr(c, 'live_pr_state', lambda n: _live(['factory', 'factory:1034397229600']))
    seen = []
    monkeypatch.setattr(c.factory_state_ledger, 'attest_assignment',
                        lambda repo, ctx: seen.append(dict(ctx)) or ctx)
    cand = c.Candidate('pr', 6365, 3, 0, '', stage=None, conflicted=True,
                       head_contributors=frozenset({'w1'}),
                       head_author_models=frozenset({'opencode-go/subq-savant-1.4-free'}))
    ctx = c.assignment_context(cand, '1034397229600')
    assert ctx['stage'] == 'factory:building' and ctx['head'] == HEAD
    assert ctx['head_contributors'] == ['w1']
    assert ctx['head_author_models'] == ['opencode-go/subq-savant-1.4-free']
    assert seen and seen[0]['stage'] == 'factory:building'


def test_real_attest_rejects_empty_stage_with_typed_error(monkeypatch):
    import factory_turso_events as ev
    monkeypatch.setattr(ev.core, 'enabled', lambda: False)
    ctx = {'kind': 'pr', 'number': 6365, 'worker': 'w', 'claim_id': 'c',
           'head': HEAD, 'stage': ''}
    # disabled store short-circuits; the validator itself is exercised below
    assert ev.attest_assignment('o/r', ctx) == ctx
    monkeypatch.setattr(ev.core, 'enabled', lambda: True)
    with pytest.raises(ev.InvalidAssignmentScope, match="stage=''"):
        ev.attest_assignment('o/r', ctx)


def test_invalid_scope_skips_item_and_releases_claim(monkeypatch, capsys):
    c = _controller(monkeypatch)
    monkeypatch.setattr(c, '_active_claim', lambda w, n, claim_id='': ('claim-1', [n]))
    monkeypatch.setattr(c, 'live_pr_state', lambda n: _live(['factory:review']))

    def bad(repo, ctx):
        raise c.factory_state_ledger.InvalidAssignmentScope('bad scope')

    monkeypatch.setattr(c.factory_state_ledger, 'attest_assignment', bad)
    released = []
    monkeypatch.setattr(
        c, 'release_worker', lambda w, reason, **kw: released.append((w, reason, kw)))
    cand = c.Candidate('pr', 7, 3, 0, '', stage='factory:review')
    with pytest.raises(c.AssignmentSkipped):
        c.assignment_context(cand, 'w1')
    assert released == [('w1', 'invalid-assignment-scope', {'expected_claim': 'claim-1'})]
    assert 'skipping pr #7' in capsys.readouterr().err
