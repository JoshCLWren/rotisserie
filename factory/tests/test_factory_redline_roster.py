"""Rosters bias only exact time-boxed targets; authority remains in trusted reservation."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".github/scripts"))

import factory_model_boost as boost
import factory_state_operations_slots as slots
import factory_turso_model_reservations as reservations
import factory_turso_operations as operations
from factory_worker_slots import worker_id

SOURCE = "opencode-free"
SUBQ = "opencode-go/subq-savant-1.4-free"
MUSE = "opencode-go/muse-ember-1.1-free"
UNTIL = 2_100_000_000


def entry(model, until=UNTIL, source=SOURCE):
    return {"source": source, "model": model, "until": until}


def ids(n):
    return [worker_id(SOURCE, i) for i in range(n)]


def test_bounded_targets_and_real_assignment_payload(monkeypatch):
    monkeypatch.setenv(boost.BOOSTS_VAR, json.dumps([
        entry(SUBQ), entry(MUSE), entry("old", 1), entry("forever", None),
        entry("opaque", source="nvidia"),
    ]))
    monkeypatch.setenv("FACTORY_MODEL_CONCURRENCY", "2")
    actual = boost.worker_targets()
    assert [(w, b.model) for w, b in actual.items()] == list(zip(ids(4), [SUBQ, MUSE] * 2))
    assert boost.targets_for_worker("nvidia", ids(1)[0]) == ()
    for index, worker in enumerate(ids(5)):
        initial = {"worker": worker, "kind": "issue", "claim_id": "a"}
        expected = {"redline": entry([SUBQ, MUSE][index % 2])} if index < 4 else {}
        assert boost.mark_assignment(initial) == {**initial, **expected}
        verify = {**initial, "action": "verify"}
        assert boost.mark_assignment(verify) == verify


def test_review_assignment_skips_redline_when_a_recorded_author_holds_the_model(monkeypatch):
    monkeypatch.setenv("GITHUB_REPOSITORY", "acme/widgets")
    monkeypatch.setenv(boost.BOOSTS_VAR, json.dumps([entry(SUBQ), entry(MUSE)]))
    monkeypatch.setenv("FACTORY_MODEL_CONCURRENCY", "2")
    review = {
        "worker": ids(4)[0], "kind": "pr", "number": 12, "stage": "factory:review",
        "claim_id": "a", "head_author_models": [SUBQ],
    }
    # The review cannot run on a model that authored the head, even when that
    # author is on another slot or no longer boosted.
    assert boost.mark_assignment(review) == review
    # Zen is the same actual model as the Go route.
    zen = {**review, "head_author_models": ["opencode/subq-savant-1.4-free"]}
    assert boost.mark_assignment(zen) == zen
    # A different author model keeps the exact redline.
    assert boost.mark_assignment(
        {**review, "head_author_models": [MUSE]}
    )["redline"]["model"] == SUBQ
    # Only independent review skips; coding still redlines.
    assert boost.mark_assignment(
        {**review, "stage": "factory:building"}
    )["redline"]["model"] == SUBQ
    # No author record keeps the redline; the trusted guard still decides.
    assert boost.mark_assignment(
        {**review, "head_author_models": []}
    )["redline"]["model"] == SUBQ


def test_positive_roster_proof_and_partial_exact_capacity(monkeypatch):
    monkeypatch.setenv(boost.BOOSTS_VAR, json.dumps([entry(SUBQ), entry(MUSE)]))
    monkeypatch.setenv("FACTORY_MODEL_CONCURRENCY", "2")
    workers = ids(5)
    rows = [{"source": SOURCE, "model": SUBQ.split("/")[1], "worker": "999"}]
    monkeypatch.setattr(reservations, "active", lambda repo: rows)
    monkeypatch.setenv("FACTORY_DISABLED_MODELS", f"{SOURCE}={MUSE}")
    checked = {"@redline_checked_sources": [SOURCE]}
    kept, why = slots.drop_exhausted_slots("org/project", workers, checked)
    assert kept == [workers[0], workers[4]]
    assert len(why) == 3
    rows.append({"source": SOURCE, "model": "*", "worker": "888"})
    assert slots.drop_exhausted_slots("org/project", workers, checked)[0] == [workers[4]]
    rows.clear()
    assert slots.drop_exhausted_slots("org/project", workers, {})[0] == [workers[4]]


@pytest.mark.parametrize("price,kept", [("0", True), ("0.01", False), (None, False)])
def test_published_catalog_must_verify_the_exact_free_route(monkeypatch, price, kept):
    source, model = "openrouter-free", "acme/model:free"
    monkeypatch.setenv(boost.BOOSTS_VAR, json.dumps([entry(model, source=source)]))
    monkeypatch.setattr(reservations, "active", lambda repo: [])
    worker = worker_id(source, 0)
    checked = {"@redline_checked_sources": [source]}
    def read(_):
        rows = [{"id": model, "pricing": {"prompt": price, "completion": "0"}}] if price else []
        return {"data": rows + [{"id": "sibling:free"}]}
    admitted, _ = slots.drop_exhausted_slots("org/project", [worker], checked, read)
    assert bool(admitted) == kept


def test_historical_ranking_cannot_replace_target_before_dispatch_cap(monkeypatch):
    monkeypatch.setenv(boost.BOOSTS_VAR, json.dumps([entry(SUBQ)]))
    monkeypatch.setenv("FACTORY_MODEL_CONCURRENCY", "1")
    target, sibling = ids(2)
    other = worker_id("nvidia", 0)
    class DB:
        def read(self, *_):
            return [{"worker": sibling, "productive": 100, "attempts": 100}]
    monkeypatch.setattr(operations.core, "store", lambda: DB())
    monkeypatch.setattr(operations.core, "enabled", lambda: True)
    assert operations.rank_workers("org/project", [other, sibling, target]) == [target, other, sibling]


def test_unknown_store_never_supplies_redline_authority(monkeypatch):
    monkeypatch.setenv(boost.BOOSTS_VAR, json.dumps([entry(SUBQ)]))
    monkeypatch.setenv("FACTORY_MODEL_CONCURRENCY", "1")
    monkeypatch.setattr(operations.core, "enabled", lambda: False)
    target, sibling = ids(2)
    kept, why = operations.filter_workers("org/project", [target, sibling])
    assert kept == [sibling]
    assert any(target in reason for reason in why)
