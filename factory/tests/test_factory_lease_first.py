"""Labels are a projection of store leases: ownership readers are lease-first.

The durable store owns lease truth. A store-held claim with no owner
label (outside claims, or a lost label PUT) must block competing
checkpoint/migration actions; a label-only claim against an
authoritatively empty store must not block, and must not authorize
either; an unreadable configured store fails closed for gating
decisions while display reads fall back to labels, annotated.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / ".github" / "scripts"
WORKFLOWS = ROOT.parent / ".github" / "workflows"
sys.path.insert(0, str(SCRIPTS))

import factory_lease_first as lease_first  # noqa: E402

REPO = "acme/widgets"


def load_module(name: str, filename: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class FakeLedger:
    """The ``factory_state_ledger`` slice the lookup needs, with failure modes."""

    def __init__(
        self,
        rows: dict[int, dict[str, Any]] | None = None,
        *,
        enabled: bool = True,
        broken: bool = False,
    ) -> None:
        self.rows = rows or {}
        self._enabled = enabled
        self.broken = broken

    def enabled(self) -> bool:
        return self._enabled

    def target_lease(self, repo: str, number: int) -> dict[str, Any] | None:
        if self.broken:
            raise RuntimeError("store unavailable")
        return self.rows.get(number)

    def list_leases(self, repo: str) -> list[dict[str, Any]]:
        if self.broken:
            raise RuntimeError("store unavailable")
        return [
            {**row, "key": f"factory-lease-v1:{repo}:target:{number}", "active": True}
            for number, row in sorted(self.rows.items())
            if row.get("active") is not False
        ]


def test_lookup_store_holder_and_authoritative_empty() -> None:
    holder = FakeLedger({7: {"worker": "46", "operation": ""}})
    found = lease_first.lookup(REPO, 7, ledger=holder)
    assert found.source == lease_first.STORE and found.consulted
    assert lease_first.describe(found.row) == "worker 46"
    empty = lease_first.lookup(REPO, 7, ledger=FakeLedger())
    assert empty.source == lease_first.STORE and empty.row is None


def test_lookup_unconfigured_falls_back_to_labels() -> None:
    found = lease_first.lookup(REPO, 7, ledger=FakeLedger(enabled=False))
    assert found.source == lease_first.LABEL and not found.consulted
    assert lease_first.lookup(REPO, 7, configured=False).source == lease_first.LABEL


def test_lookup_configured_but_unreadable_is_unavailable_not_label() -> None:
    found = lease_first.lookup(REPO, 7, ledger=FakeLedger(broken=True))
    assert found.source == lease_first.UNAVAILABLE and "store unavailable" in found.error


def test_predicates_store_wins_over_labels() -> None:
    own_label = ["factory:46"]
    foreign_label = ["factory:42"]
    store_own = lease_first.Lookup(lease_first.STORE, {"worker": "46"})
    store_foreign = lease_first.Lookup(lease_first.STORE, {"worker": "", "operation": "external:a/b"})
    store_empty = lease_first.Lookup(lease_first.STORE, None)
    label_own = lease_first.Lookup(lease_first.LABEL)
    unavailable = lease_first.Lookup(lease_first.UNAVAILABLE, error="down")
    # The worker's own store lease authorizes even with no owner label.
    assert lease_first.must_hold(store_own, "46", [])
    # A foreign/outside store lease blocks even when the label says 46.
    assert not lease_first.must_hold(store_foreign, "46", own_label)
    assert lease_first.foreign_holder(store_foreign, "46", own_label)
    # An authoritatively empty store leases nothing: the stale foreign
    # label does not block, and the own label alone does not authorize.
    assert not lease_first.foreign_holder(store_empty, "46", foreign_label)
    assert not lease_first.any_holder(store_empty, foreign_label)
    assert not lease_first.must_hold(store_empty, "46", own_label)
    # Unconfigured fallback keeps the exact pre-change label rule.
    assert lease_first.must_hold(label_own, "46", own_label)
    assert not lease_first.must_hold(label_own, "46", foreign_label)
    assert lease_first.foreign_holder(label_own, "46", foreign_label)
    # Unavailable: gating fails closed on every predicate.
    assert not lease_first.must_hold(unavailable, "46", own_label)
    assert lease_first.foreign_holder(unavailable, "46", own_label)
    assert lease_first.any_holder(unavailable, own_label)


def test_store_holders_reads_one_listing_and_skips_expired() -> None:
    ledger = FakeLedger({
        7: {"worker": "46"},
        8: {"worker": "47", "active": False},
        9: {"worker": "", "operation": "external:agent/label"},
    })
    source, holders, error = lease_first.store_holders(REPO, [7, 8, 9, 10], ledger=ledger)
    assert (source, error) == (lease_first.STORE, "")
    assert holders[7] is not None and holders[8] is None and holders[9] is not None
    assert holders[10] is None
    own = lease_first.lookup(REPO, 7, ledger=FakeLedger(enabled=False))
    assert lease_first.store_holders(REPO, [7], ledger=FakeLedger(enabled=False)) == (
        lease_first.LABEL, {}, "",
    )
    assert own.source == lease_first.LABEL
    source, holders, error = lease_first.store_holders(REPO, [7], ledger=FakeLedger(broken=True))
    assert source == lease_first.UNAVAILABLE and holders == {} and "unavailable" in error


def _install_store(monkeypatch: pytest.MonkeyPatch, ledger: FakeLedger) -> None:
    """Point the real lease-first lookup at the fake ledger through the environment."""
    fake = ModuleType("factory_state_ledger")
    fake.target_lease = ledger.target_lease  # type: ignore[attr-defined]
    fake.enabled = ledger.enabled  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "factory_state_ledger", fake)
    monkeypatch.delenv("FACTORY_TURSO_URL", raising=False)
    if ledger.enabled():
        monkeypatch.setenv("FACTORY_STATE_SQLITE", "/tmp/fake-store.sqlite3")
    else:
        monkeypatch.delenv("FACTORY_STATE_SQLITE", raising=False)


def _checkpoint(monkeypatch: pytest.MonkeyPatch, ledger: FakeLedger) -> ModuleType:
    _install_store(monkeypatch, ledger)
    handoff = load_module("checkpoint_handoff_lease_first", "factory_checkpoint_handoff.py")
    monkeypatch.setattr(
        handoff, "verified_run",
        lambda *_: {"id": 12345, "status": "in_progress",
                    "display_title": "Factory 46 · fixed-model entry"},
    )
    monkeypatch.setattr(handoff, "recovery_prs", lambda *_: [])
    return handoff


def _check_write(monkeypatch: pytest.MonkeyPatch, ledger: FakeLedger, labels: list[str]) -> bool:
    handoff = _checkpoint(monkeypatch, ledger)
    issue = {"number": 4853, "state": "open", "labels": [{"name": name} for name in labels]}
    monkeypatch.setattr(handoff, "obj", lambda *_: issue)
    return bool(handoff.check_write(REPO, "12345", "issue", 4853, "46"))


def test_checkpoint_store_claim_without_label_blocks_and_own_store_lease_passes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    outside = FakeLedger({4853: {"worker": "", "operation": "external:agent/label"}})
    assert not _check_write(monkeypatch, outside, ["factory", "factory:unowned"])
    assert not _check_write(monkeypatch, outside, ["factory", "factory:46"])
    own = FakeLedger({4853: {"worker": "46"}})
    assert _check_write(monkeypatch, own, ["factory", "factory:unowned"])


def test_checkpoint_label_only_neither_authorizes_nor_blocks_when_store_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Store configured-empty: the label cannot substitute for a lease...
    assert not _check_write(monkeypatch, FakeLedger(), ["factory", "factory:46"])
    # ...and a stale foreign label does not supply/deny ownership either:
    # with the worker's own store lease the fence passes.
    own = FakeLedger({4853: {"worker": "46"}})
    assert _check_write(monkeypatch, own, ["factory", "factory:42"])


def test_checkpoint_unavailable_store_fails_closed_and_unconfigured_uses_labels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert not _check_write(
        monkeypatch, FakeLedger(broken=True), ["factory", "factory:46"],
    )
    plain = FakeLedger(enabled=False)
    assert _check_write(monkeypatch, plain, ["factory", "factory:46"])
    assert not _check_write(monkeypatch, plain, ["factory", "factory:42"])


def _lane() -> ModuleType:
    lane = load_module("factory_migration_lane_lease_first", "factory_migration_lane.py")
    lane.waiting_issues = lambda: []
    return lane


def _migration_pr(lane: ModuleType, number: int, stage: str, owner: str = "factory:unowned") -> Any:
    return lane.MigrationPr(
        number=number,
        created_at="2026-08-28T12:00:00Z",
        labels=frozenset({"factory", owner, stage}),
        branch=f"factory/43-{number}-test",
    )


def test_migration_store_only_claim_wins_the_lane() -> None:
    lane = _lane()
    leased = _migration_pr(lane, 1971, "factory:review")
    ready = _migration_pr(lane, 1980, "factory:ready")
    holders = {1971: {"worker": "", "operation": "external:agent/label"}, 1980: None}
    holder, park, _ = lane.plan_lane([ready, leased], holders)
    assert holder == 1971 and park == (1980,)


def test_migration_label_only_claim_leases_nothing_when_store_empty() -> None:
    lane = _lane()
    stale_labelled = _migration_pr(lane, 1971, "factory:review", owner="factory:57")
    ready = _migration_pr(lane, 1980, "factory:ready")
    holder, park, _ = lane.plan_lane([stale_labelled, ready], {1971: None, 1980: None})
    assert holder == 1980 and park == (1971,)
    # Without store evidence the label fallback is unchanged.
    holder, park, _ = lane.plan_lane([ready, stale_labelled])
    assert holder == 1971 and park == (1980,)


def test_migration_two_store_holders_fail_closed() -> None:
    lane = _lane()
    first = _migration_pr(lane, 1971, "factory:review")
    second = _migration_pr(lane, 1980, "factory:ci")
    holders = {1971: {"worker": "57"}, 1980: {"worker": "", "operation": "external:a/b"}}
    with pytest.raises(lane.LaneConflictError, match="multiple migration finalizers"):
        lane.plan_lane([first, second], holders)


def test_migration_reconcile_unavailable_store_refuses_to_move_labels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lane = _lane()
    monkeypatch.setattr(lane, "current_migration_prs", lambda: [_migration_pr(lane, 1971, "factory:review")])
    monkeypatch.setattr(
        lane.lease_first, "store_holders",
        lambda *a, **k: (lease_first.UNAVAILABLE, {}, "RuntimeError: down"),
    )
    monkeypatch.setattr(lane, "replace_labels", lambda *a: pytest.fail("no label moves"))
    monkeypatch.setattr(lane, "ensure_wait_label", lambda: pytest.fail("no label moves"))
    with pytest.raises(lane.LaneConflictError, match="lease read unavailable"):
        lane.reconcile()


@pytest.mark.parametrize(
    "workflow",
    [
        "fixed-model-factory-dispatch.yml",
        "factory-pr-review-wakeup.yml",
        "factory-check-projection.yml",
        "factory-migration-lane-release.yml",
        "factory-checkpoint-reconcile.yml",
    ],
)
def test_decision_workflows_read_leases_through_the_lease_first_lookup(workflow: str) -> None:
    text = (WORKFLOWS / workflow).read_text(encoding="utf-8")
    if workflow == "fixed-model-factory-dispatch.yml":
        assert "factory_lease_first" in text and "lookup.consulted" in text
        assert "external_holder" not in text
    elif workflow == "factory-pr-review-wakeup.yml":
        assert "factory_lease_first" in text
        # A configured but unreadable store suppresses the wake (fail
        # closed); it must not fall back to an owner-label guess.
        assert "lease_first.UNAVAILABLE" in text
        assert "factory-store" in text and "FACTORY_TURSO_READ_TOKEN" in text
    elif workflow == "factory-check-projection.yml":
        assert "factory_lease_first" in text
        assert "lease_first.UNAVAILABLE" in text
    else:
        assert "factory-store" in text and "FACTORY_TURSO_READ_TOKEN" in text
    # The old label-only jq leased checks are gone from the wakeups.
    assert 'select(test("^factory:([0-9]+|local)$"))' not in text
