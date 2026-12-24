"""Ownership contradictions between owner labels and the store lease."""

from __future__ import annotations

import pytest
from test_factory_board import (  # type: ignore[import-not-found]
    build,
    labelled,
    pull,
    rows,
    snapshot,
)
from test_factory_console import offer  # type: ignore[import-not-found]

from rotisserie.factory_console.service import board


@pytest.mark.parametrize(
    "labels",
    [
        ("agent:one", "factory:unowned"),
        ("agent:one", "agent:two"),
        ("factory:3", "factory:5"),
        ("factory:claimed",),
    ],
)
def test_contradictory_ownership_blocks_a_ready_row(labels: tuple[str, ...]) -> None:
    data = build(snapshot(offer("pr:9", "review")), pulls=[pull(9, *labels)])

    row = rows(data)["pr:9"]
    assert row["executable"] is False
    assert row["ownership_conflicts"]
    assert data["metrics"]["ownership_conflicts"] == 1


def test_one_owner_is_not_a_conflict() -> None:
    assert board.ownership({"agent:a"}, {"operation": "external:b/agent.a"})[1] == []
    assert board.ownership({"factory:claimed", "via:outside/x"}, None)[1] == []


def test_an_expired_worker_lease_is_not_an_owner() -> None:
    expired = {"worker": "7", "active": False, "operation": ""}
    assert board.ownership({"factory:unowned"}, expired)[1] == []
    # An outside claim holds until it is released or revoked, expired or not.
    outside = {"operation": "external:b/agent.a", "active": False}
    assert board.ownership({"factory:unowned"}, outside)[1] == [
        "labelled factory:unowned but the store holds a lease"
    ]


def test_linked_issue_owner_conflicts_with_the_pull_request_owner() -> None:
    data = build(
        snapshot(offer("pr:9", "review")),
        pulls=[pull(9, "factory:3", body="Closes #4")],
        issues=[labelled(4, "factory:5")],
    )

    assert rows(data)["pr:9"]["linked_issue"] == 4
    assert rows(data)["pr:9"]["executable"] is False


def test_leases_and_held_issues_are_shown() -> None:
    lease = {"worker": "factory:7", "expires_at": "later", "active": True}
    data = build(
        snapshot(holds=[{"target": "issue:4", "reasons": ["leased"], "lease": lease}]),
        issues=[labelled(4, "factory:unowned"), labelled(5)],
    )

    assert data["held_issues"] == [{"reasons": ["leased"], "numbers": [4]}]
    assert data["ownership_conflicts"][0]["target"] == "issue:4"


@pytest.mark.parametrize("target", ["pr:9", "issue:4"])
@pytest.mark.parametrize(
    ("labels", "lease", "holder"),
    [
        (("factory:42",), None, "factory:42"),
        (("factory:local",), None, "factory:local"),
        (("factory:claimed", "via:outside/x"), None, "factory:claimed"),
        (("agent:a",), {"operation": "external:b/agent.a", "active": False}, "agent:a"),
        ((), {"worker": "7", "active": True}, "7"),
        ((), {"operation": "blocked-recovery", "active": True}, "store lease"),
    ],
)
def test_ready_snapshot_cannot_advertise_a_known_holder(
    target: str, labels: tuple[str, ...], lease: dict[str, object] | None, holder: str
) -> None:
    candidate = offer(target, "review" if target.startswith("pr:") else "implement")
    if lease is not None:
        candidate["lease"] = lease
    held_pull = [pull(9, *labels)] if target == "pr:9" else []
    held_issue = [labelled(4, *labels)] if target == "issue:4" else []
    data = build(
        snapshot(candidate, offer("pr:10", "review")),
        pulls=[*held_pull, pull(10, "factory:unowned")],
        issues=held_issue,
    )
    found = rows(data)
    row = found[target]
    assert row["rank"] == 1 and row["baste_ready"] is True
    assert row["owner"] == holder and not row["ownership_conflicts"]
    assert row["executable"] is False
    assert f"held by {holder}" in row["why_not"]
    assert row["next_action"] == f"Held by {holder}; leave it to the holder"
    assert found["pr:10"]["rank"] == 2 and found["pr:10"]["executable"] is True
    assert data["metrics"]["baste_ready"] == 2 and data["metrics"]["executable"] == 1


def test_linked_issue_holder_vetoes_ready_pull_without_ownership_conflict() -> None:
    data = build(
        snapshot(offer("pr:9", "review")),
        pulls=[pull(9, "factory:unowned", body="Closes #4")],
        issues=[labelled(4, "factory:local")],
    )
    row = rows(data)["pr:9"]
    assert row["baste_ready"] and row["linked_issue"] == 4
    assert row["owner"] == "factory:local" and not row["ownership_conflicts"]
    assert not row["executable"]
    assert row["why_not"] == ["held by factory:local"]
    assert row["next_action"] == "Held by factory:local; leave it to the holder"


def test_expired_worker_lease_does_not_veto_genuinely_unowned_ready_pull() -> None:
    entry = offer("pr:9", "review")
    entry["lease"] = {"worker": "7", "active": False}
    row = rows(build(snapshot(entry), pulls=[pull(9, "factory:unowned")]))["pr:9"]
    assert row["baste_ready"] and row["executable"]
    assert row["owner"] == "" and row["why_not"] == []
