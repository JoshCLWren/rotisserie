"""End-to-end selection proof for #364: provenance, cycles, stale snapshots, leases.

Companion to ``test_factory_deps_selection_e2e.py``: the same real controller
``reconcile`` -> ``assign_from_pool`` production path, covering the cases that
must keep holding or keep releasing nothing. No manual label edits anywhere.
"""

from __future__ import annotations

from typing import Any

import factory_deps as deps
import pytest

from tests import deps_selection_support as support


@pytest.fixture
def world(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Any,
) -> support.World:
    return support.World(support.load_controller(), monkeypatch, capsys, tmp_path)


def test_factory_owned_edge_is_released_only_by_prerequisite_closure(world: support.World) -> None:
    """Body removal alone never releases an independent factory-origin edge."""
    world.seed([1, 2])
    world.links = [deps.Link(1, 2, "blocks", "factory")]
    world.bodies[2] = "Blocked by #1"

    printed = world.reconcile()
    assert printed["dependencies"]["released"] == 0
    assert deps.Link(1, 2, "blocks", "factory") in world.links
    assert [link.origin for link in world.links if (link.src, link.dst) == (1, 2)] == ["factory"]
    assert "factory:blocked" in world.labels[2]
    assert 2 not in world.dispatch_walk()

    world.bodies[2] = "No longer blocked"
    printed = world.reconcile()
    assert printed["dependencies"]["released"] == 0
    assert deps.Link(1, 2, "blocks", "factory") in world.links
    assert "factory:blocked" in world.labels[2]
    assert 2 not in world.dispatch_walk()

    world.open_numbers = [2]
    world.closed_numbers = [1]
    printed = world.reconcile()
    assert printed["dependencies"]["released_links"] == [
        {
            **deps.Link(1, 2, "blocks", "factory").to_dict(),
            "reason": "prerequisite-closed",
        }
    ]
    assert world.links == []
    assert "factory:blocked" not in world.labels[2]
    assert 2 in world.dispatch_walk()


def test_body_owned_edge_is_mirrored_and_removed_without_a_release_audit(
    world: support.World,
) -> None:
    """Body provenance stays body: a body edit removes the row, no factory release."""
    world.seed([1, 2])
    world.bodies[2] = "Blocked by #1"

    printed = world.reconcile()
    assert printed["dependencies"]["added"] == 1
    assert world.links == [deps.Link(1, 2, "blocks", "body")]
    assert "factory:blocked" in world.labels[2]
    assert 2 not in world.dispatch_walk()

    world.bodies[2] = "No longer blocked"
    printed = world.reconcile()
    assert printed["dependencies"]["removed"] == 1
    assert printed["dependencies"]["released"] == 0
    assert world.links == []
    assert "factory:blocked" not in world.labels[2]
    assert 2 in world.dispatch_walk()


def test_cycle_members_stay_held_while_unrelated_work_is_exposed(world: support.World) -> None:
    world.seed([1, 2, 3])
    world.bodies[1] = "Blocked by #2"
    world.bodies[2] = "Blocked by #1"

    printed = world.reconcile()
    cycles = printed["dependencies"]["cycles"]
    assert len(cycles) == 1 and set(cycles[0]) == {1, 2}
    assert printed["dependencies"]["released"] == 0
    assert {1, 2} <= set(printed["blocked_labels"]["applied"])
    for number in (1, 2):
        assert "factory:blocked" in world.labels[number]
    assert {deps.Link(1, 2, "blocks", "body"), deps.Link(2, 1, "blocks", "body")} <= set(
        world.links
    )

    walked = world.dispatch_walk()
    assert 1 not in walked and 2 not in walked
    assert 3 in walked


def test_body_free_snapshot_keeps_stored_links_and_releases_nothing(world: support.World) -> None:
    """A row without a hydrated body is unknown: no deletion and no release."""
    world.seed([1, 2, 3])
    world.links = [deps.Link(1, 2, "blocks", "body"), deps.Link(1, 3, "blocks", "factory")]
    world.bodies[2] = "No longer blocked"
    world.bodies[3] = "No longer blocked"
    world.body_free = {2, 3}

    printed = world.reconcile()
    assert printed["dependencies"]["removed"] == 0
    assert printed["dependencies"]["released"] == 0
    assert deps.Link(1, 2, "blocks", "body") in world.links
    assert deps.Link(1, 3, "blocks", "factory") in world.links
    assert "factory:blocked" in world.labels[2]
    assert "factory:blocked" in world.labels[3]
    walked = world.dispatch_walk()
    assert 2 not in walked and 3 not in walked and 1 in walked

    # Hydrated bodies prove the body edge is genuinely gone: the body row is
    # deleted, while the independent factory row still holds (prerequisite open).
    world.body_free = set()
    printed = world.reconcile()
    assert printed["dependencies"]["removed"] == 1
    assert printed["dependencies"]["released"] == 0
    assert deps.Link(1, 2, "blocks", "body") not in world.links
    assert deps.Link(1, 3, "blocks", "factory") in world.links
    assert "factory:blocked" not in world.labels[2]
    assert "factory:blocked" in world.labels[3]
    walked = world.dispatch_walk()
    assert 2 in walked and 3 not in walked


def test_unresolved_replacement_and_annotation_links_hold_and_release_nothing(
    world: support.World,
) -> None:
    """Supersedes/duplicates/related and quoted code never gate selection."""
    world.seed([1, 2, 3, 4])
    links = [
        deps.Link(1, 2, "supersedes", "factory"),
        deps.Link(3, 4, "duplicates", "operator"),
        deps.Link(1, 4, "related", "factory"),
    ]
    world.links = sorted(links)
    world.bodies[2] = (
        "Supersedes #1 while the replacement is unresolved.\n\n```\nBlocked by #1\n```\n"
    )
    world.bodies[4] = "Duplicate of #3.\n\nRelated to #1; mentions #2."

    printed = world.reconcile()
    assert printed["dependencies"]["added"] == 0
    assert printed["dependencies"]["removed"] == 0
    assert printed["dependencies"]["released"] == 0
    assert printed["dependencies"]["cycles"] == []
    assert printed["blocked_labels"] == {"released": [], "applied": []}
    assert sorted(world.links) == sorted(links)
    for number in (1, 2, 3, 4):
        assert "factory:blocked" not in world.labels[number]
    walked = world.dispatch_walk()
    assert {1, 2, 3, 4} <= set(walked)


def test_active_owner_label_defers_sibling_release_and_projection(world: support.World) -> None:
    world.seed([10, 11, 12])
    world.links = [
        deps.Link(10, 11, "parent-child", "factory"),
        deps.Link(10, 12, "parent-child", "factory"),
        deps.Link(11, 12, "blocks", "factory"),
    ]
    world.bodies[12] = "No longer blocked"
    world.labels[12] = ["factory", "factory:7"]

    printed = world.reconcile()
    assert printed["dependencies"]["released"] == 0
    assert deps.Link(11, 12, "blocks", "factory") in world.links
    # An active owner is gated: the projection leaves its labels untouched.
    assert world.labels[12] == ["factory", "factory:7"]
    assert not any(number == 12 for number, _labels in world.puts)
    assert 12 not in world.dispatch_walk()


def test_denied_operation_lease_blocks_projection_writes_but_not_holds(
    world: support.World,
) -> None:
    world.seed([1, 2])
    world.bodies[2] = "Blocked by #1"
    world.denied_fences = {2}

    printed = world.reconcile()
    assert printed["dependencies"]["added"] == 1
    assert printed["blocked_labels"] == {"released": [], "applied": []}
    assert world.puts == []
    assert "factory:blocked" not in world.labels[2]
    # Selection still holds #2 from the reconciled graph while the label is fenced.
    assert 2 not in world.dispatch_walk()


def test_human_hold_label_is_never_projected_away(world: support.World) -> None:
    world.seed([1, 2])
    world.bodies[2] = "Blocked by #1"
    world.labels[2] = ["factory", "factory:unowned", "factory:blocked", "needs-human"]

    printed = world.reconcile()
    assert printed["blocked_labels"] == {"released": [], "applied": []}
    assert world.puts == []

    world.open_numbers = [2]
    world.closed_numbers = [1]
    world.bodies[2] = "No longer blocked"
    printed = world.reconcile()
    assert printed["dependencies"]["removed"] == 1
    assert printed["blocked_labels"] == {"released": [], "applied": []}
    assert world.puts == []
    assert "factory:blocked" in world.labels[2]
    assert "needs-human" in world.labels[2]
