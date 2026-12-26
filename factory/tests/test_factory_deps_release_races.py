"""Automatic dependency release is fenced by the transaction, not a stale lease read."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import factory_deps as deps
import factory_state_ledger as ledger
import factory_turso_leases as leases
import pytest
from factory_libsql import StoreError
from tests.test_factory_deps import _split_siblings, issue, store

__all__ = ["store"]


def events(db: Any, repo: str) -> list[dict[str, Any]]:
    return [
        json.loads(row["detail"])
        for row in db.read(
            "SELECT detail FROM factory_state_events WHERE repo = :repo"
            " AND event_type = 'dependency_released' ORDER BY id",
            {"repo": repo},
        )
    ]


def interleave(db: Any, monkeypatch: pytest.MonkeyPatch, action: Callable[[], None]) -> None:
    """Run a competing transaction after planning and before the real write batch."""
    original = db.batch

    def batch(statements: Any) -> Any:
        monkeypatch.setattr(db, "batch", original)
        action()
        return original(statements)

    monkeypatch.setattr(db, "batch", batch)


def test_late_target_claim_defers_release_without_an_audit(
    store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    db, repo = store
    _split_siblings(repo)
    rows = [issue(11), issue(12, "Dependency removed")]
    tokens = []

    def claim() -> None:
        token = leases.acquire_operation_lease(repo, "test", 12)
        assert token
        tokens.append(token)

    interleave(db, monkeypatch, claim)
    report = deps.reconcile(repo, rows)
    assert report["released"] == 0 and report["released_links"] == []
    assert deps.blockers(repo, 12, open_numbers={11, 12}) == [11]
    assert events(db, repo) == []
    assert leases.release_operation_lease(repo, 12, tokens[0], "test")
    assert deps.reconcile(repo, rows)["released"] == 1
    assert len(events(db, repo)) == 1


def test_expired_outside_claim_still_holds_dependency(store: Any) -> None:
    db, repo = store
    _split_siblings(repo)
    claim = ledger.reserve_external(
        repo,
        "alice",
        "agent.test",
        [12],
        target="issue:12",
        action="implement",
        head=None,
        observed_wip=0,
        wip_limit=8,
        offer_at="2026-11-22T00:00:00+00:00",
    )
    assert claim["status"] == "reserved"
    db.batch(
        [
            (
                "UPDATE factory_lease SET expires_at = unixepoch() - 60 WHERE claim_id = :claim",
                {"claim": claim["claim_id"]},
            )
        ]
    )
    assert deps.reconcile(repo, [issue(11), issue(12)])["released"] == 0
    assert deps.blockers(repo, 12, open_numbers={11, 12}) == [11]
    assert events(db, repo) == []


def test_late_operator_upgrade_is_not_reported_as_released(
    store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    db, repo = store
    _split_siblings(repo)

    def upgrade() -> None:
        assert deps.add(repo, 11, 12, "blocks", origin="operator") == "added"

    interleave(db, monkeypatch, upgrade)
    report = deps.reconcile(repo, [issue(11), issue(12)])
    assert report["released"] == 0 and report["released_links"] == []
    assert deps.Link(11, 12, "blocks", "operator") in deps.read_links(repo)
    assert events(db, repo) == []


def test_late_parent_removal_defers_sibling_release(
    store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    db, repo = store
    _split_siblings(repo)

    def remove_parent() -> None:
        assert deps.remove(repo, 10, 12, "parent-child")

    interleave(db, monkeypatch, remove_parent)
    assert deps.reconcile(repo, [issue(11), issue(12)])["released"] == 0
    assert deps.blockers(repo, 12, open_numbers={11, 12}) == [11]
    assert events(db, repo) == []


def test_two_reconciliations_report_only_the_committed_release(
    store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    db, repo = store
    _split_siblings(repo)
    rows = [issue(11), issue(12)]

    def competing() -> None:
        assert deps.reconcile(repo, rows)["released"] == 1

    interleave(db, monkeypatch, competing)
    assert deps.reconcile(repo, rows)["released"] == 0
    assert len(events(db, repo)) == 1
    assert deps.reconcile(repo, rows)["released"] == 0


def test_readded_factory_edge_has_a_new_real_release_receipt(store: Any) -> None:
    db, repo = store
    _split_siblings(repo)
    rows = [issue(11), issue(12)]
    assert deps.reconcile(repo, rows)["released"] == 1
    assert deps.add(repo, 11, 12, "blocks") == "added"
    assert deps.reconcile(repo, rows)["released"] == 1
    receipts = events(db, repo)
    assert len(receipts) == 2
    assert receipts[0]["event_id"] != receipts[1]["event_id"]


def test_unknown_prerequisite_state_does_not_release_independent_edge(store: Any) -> None:
    db, repo = store
    assert deps.add(repo, 1, 2, "blocks") == "added"
    rows = [issue(1, state="UNKNOWN"), issue(2)]
    assert deps.reconcile(repo, rows)["released"] == 0
    retained = deps.read_links(repo)
    assert deps.Link(1, 2, "blocks", "factory") in retained
    assert deps.graph(rows, retained).blockers(2) == (1,)
    assert events(db, repo) == []


def test_release_batch_failure_keeps_edge_and_audit_atomic(
    store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    db, repo = store
    _split_siblings(repo)
    original = db.batch

    def fail_after_release(statements: Any) -> Any:
        return original([*statements, ("INSERT INTO nonexistent_table VALUES (1)", {})])

    monkeypatch.setattr(db, "batch", fail_after_release)
    with pytest.raises(StoreError):
        deps.reconcile(repo, [issue(11), issue(12)])
    monkeypatch.setattr(db, "batch", original)
    assert deps.Link(11, 12, "blocks", "factory") in deps.read_links(repo)
    assert events(db, repo) == []
