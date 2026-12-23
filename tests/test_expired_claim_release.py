"""The label doctor ends an outside claim that has been expired past the hold."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest
from test_label_claims import NOW, FakeGitHub, snapshot  # type: ignore[import-not-found]

from rotisserie.factory_console.github import GitHub
from rotisserie.factory_console.service import expired_claims, external, frontier, labels


class Store:
    """Target leases by item, with the store's own claim-id fence on a revoke."""

    def __init__(self) -> None:
        self.leases: dict[int, dict[str, object]] = {}
        self.revoked: list[str] = []
        self.problem = ""

    def hold(self, number: int, claim: str, expired_for: timedelta, **over: object) -> None:
        self.leases[number] = {
            "claim_id": claim,
            "operation": "external:alice/label",
            "expires_at": (NOW - expired_for).isoformat(),
            "active": expired_for < timedelta(0),
            **over,
        }

    def revoke_external(
        self, repo: str, operator: str, claim_id: str, *, reason: str
    ) -> dict[str, Any]:
        held = [n for n, lease in self.leases.items() if lease["claim_id"] == claim_id]
        if not held:
            return {"status": "conflict", "reason": "claim_missing_or_replaced"}
        for number in held:
            del self.leases[number]
        self.revoked.append(claim_id)
        return {"status": "revoked", "claim_id": claim_id, "targets": held}


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Store:
    fake = Store()
    monkeypatch.setattr(
        frontier,
        "_active_leases",
        lambda repo: ({}, fake.problem) if fake.problem else (dict(fake.leases), ""),
    )
    monkeypatch.setattr(
        external, "ledger", lambda: SimpleNamespace(revoke_external=fake.revoke_external)
    )
    return fake


def claimed(number: int) -> FakeGitHub:
    github = FakeGitHub({number: {"factory", "factory:unowned", "factory:claimed"}})
    github.updated[number] = (NOW - timedelta(minutes=5)).isoformat().replace("+00:00", "Z")
    github.events[number] = [
        {
            "event": "labeled",
            "created_at": (NOW - timedelta(days=2)).isoformat().replace("+00:00", "Z"),
            "label": {"name": "factory:claimed"},
            "actor": {"login": "alice"},
        },
        {
            "event": "labeled",
            "created_at": github.updated[number],
            "label": {"name": "database"},
            "actor": {"login": "alice"},
        },
    ]
    return github


def repair(github: FakeGitHub, **over: Any) -> labels.Report:
    return labels.repair(cast(GitHub, github), now=NOW, snapshot=snapshot(), **over)


def test_one_pass_ends_a_dead_claim_and_clears_its_label(store: Store) -> None:
    store.hold(7, "claim-7", timedelta(hours=25))
    github = claimed(7)
    report = repair(github)
    assert store.revoked == ["claim-7"]
    assert ("remove", 7, "factory:claimed") in github.writes
    assert report.to_dict()["released_claims"] == [
        {"claim_id": "claim-7", "numbers": [7], "status": "released"}
    ]


def test_a_claim_expired_past_the_hold_is_ended(store: Store) -> None:
    store.hold(7, "claim-7", timedelta(hours=3))
    report = repair(claimed(7))
    assert store.revoked == ["claim-7"]
    assert report.to_dict()["released_claims"] == [
        {"claim_id": "claim-7", "numbers": [7], "status": "released"}
    ]


@pytest.mark.parametrize(
    ("expired_for", "over"),
    [
        (timedelta(hours=-1), {}),
        (timedelta(hours=1), {}),
        (timedelta(days=3), {"active": True}),
        (timedelta(days=3), {"operation": "implement"}),
        (timedelta(days=3), {"expires_at": ""}),
    ],
    ids=["live", "recently-expired", "live-on-the-store-clock", "factory-worker", "unknown-expiry"],
)
def test_other_claims_keep_their_item(
    store: Store, expired_for: timedelta, over: dict[str, object]
) -> None:
    store.hold(7, "claim-7", expired_for, **over)
    report = repair(claimed(7))
    assert store.revoked == [] and report.released_claims == []
    assert 7 in store.leases


def test_a_claim_on_an_issue_and_its_pr_is_ended_once(store: Store) -> None:
    store.hold(7, "claim-7", timedelta(days=2))
    store.hold(8, "claim-7", timedelta(days=2))
    done = expired_claims.release(cast(GitHub, FakeGitHub()), NOW)
    assert store.revoked == ["claim-7"]
    assert done == [{"claim_id": "claim-7", "numbers": [7, 8], "status": "released"}]


def test_an_unavailable_store_ends_nothing(store: Store) -> None:
    store.hold(7, "claim-7", timedelta(days=2))
    store.problem = "store is down"
    github = claimed(7)
    assert repair(github).released_claims == []
    assert store.revoked == [] and github.writes == []


def test_a_claim_replaced_meanwhile_is_reported_not_ended(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.hold(7, "claim-7", timedelta(days=2))
    stale = dict(store.leases)
    store.leases[7] = {**stale[7], "claim_id": "claim-new"}
    monkeypatch.setattr(frontier, "_active_leases", lambda repo: (stale, ""))
    done = expired_claims.release(cast(GitHub, FakeGitHub()), NOW)
    assert store.revoked == [] and 7 in store.leases
    assert done[0]["status"] == "failed" and done[0]["reason"] == "claim_missing_or_replaced"


def test_a_partial_pass_ends_no_claim(store: Store) -> None:
    store.hold(7, "claim-7", timedelta(days=2))
    github = claimed(7)
    repair(github, items=[github._row(7)])
    assert store.revoked == []
