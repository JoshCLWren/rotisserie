"""End-to-end selection proof for #364: reconcile -> label projection -> dispatch walk.

Drives the real controller ``reconcile`` command (closed fetch + store leases
+ deps reconcile + blocked-label projection) and the real ``assign_from_pool``
candidate walk, with only the gh/store seams faked (the #588 pattern). No
manual label edits: every label change below comes from the projection.
"""

from __future__ import annotations

import json
import re
from types import SimpleNamespace
from typing import Any

import factory_deps as deps
import pytest

from tests import deps_selection_support as support

_HYDRATE = support._REAL_HYDRATE


@pytest.fixture
def world(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Any,
) -> support.World:
    return support.World(support.load_controller(), monkeypatch, capsys, tmp_path)


def test_body_edge_held_then_released_by_prerequisite_closure_becomes_selectable(
    world: support.World,
) -> None:
    world.seed([1, 2])
    world.bodies[2] = "Blocked by #1"

    printed = world.reconcile()
    assert "factory:blocked" in world.labels[2]
    assert 2 in printed["blocked_labels"]["applied"]
    assert 2 not in world.dispatch_walk()

    world.open_numbers = [2]
    world.closed_numbers = [1]
    world.bodies[2] = "No longer blocked"
    printed = world.reconcile()
    assert printed["dependencies"]["removed"] == 1
    assert 2 in printed["blocked_labels"]["released"]
    assert "factory:blocked" not in world.labels[2]
    assert 2 in world.dispatch_walk()


def test_sibling_factory_edge_released_by_body_edit_becomes_selectable(
    world: support.World,
) -> None:
    world.seed([10, 11, 12])
    world.links = [
        deps.Link(10, 11, "parent-child", "factory"),
        deps.Link(10, 12, "parent-child", "factory"),
        deps.Link(11, 12, "blocks", "factory"),
    ]
    world.bodies[12] = "Blocked by:\n- #11"

    world.reconcile()
    assert "factory:blocked" in world.labels[12]
    assert 12 not in world.dispatch_walk()

    world.bodies[12] = "No longer blocked"
    printed = world.reconcile()
    assert printed["dependencies"]["released"] == 1
    assert printed["dependencies"]["released_links"][0]["reason"] == "sibling-body-removed"
    assert 12 in printed["blocked_labels"]["released"]
    assert "factory:blocked" not in world.labels[12]
    assert 12 in world.dispatch_walk()


def test_operator_edge_holds_after_body_removal_and_survives_closure(
    world: support.World,
) -> None:
    world.seed([1, 2])
    world.links = [deps.Link(1, 2, "blocks", "operator")]
    world.bodies[2] = "Blocked by #1"

    world.reconcile()
    assert "factory:blocked" in world.labels[2]
    assert 2 not in world.dispatch_walk()

    world.bodies[2] = "No longer blocked"
    printed = world.reconcile()
    assert printed["dependencies"]["released"] == 0
    assert deps.Link(1, 2, "blocks", "operator") in world.links
    assert "factory:blocked" in world.labels[2]
    assert 2 not in world.dispatch_walk()

    # Closure never releases the operator row itself (it holds again if the
    # prerequisite reopens); while closed it holds nothing, per the shared
    # open-blocker graph semantics every slice preserves.
    world.open_numbers = [2]
    world.closed_numbers = [1]
    world.reconcile()
    assert deps.Link(1, 2, "blocks", "operator") in world.links
    world.open_numbers = [1, 2]
    world.closed_numbers = []
    world.reconcile()
    assert "factory:blocked" in world.labels[2]
    assert 2 not in world.dispatch_walk()


def test_leased_dependent_is_neither_released_nor_selected(world: support.World) -> None:
    world.seed([10, 11, 12])
    world.links = [
        deps.Link(10, 11, "parent-child", "factory"),
        deps.Link(10, 12, "parent-child", "factory"),
        deps.Link(11, 12, "blocks", "factory"),
    ]
    world.bodies[12] = "Blocked by:\n- #11"
    world.leases = [{"active": True, "targets": [12]}]

    world.reconcile()
    assert "factory:blocked" in world.labels[12]
    assert 12 not in world.dispatch_walk()

    world.bodies[12] = "No longer blocked"
    printed = world.reconcile()
    assert printed["dependencies"]["released"] == 0
    assert deps.Link(11, 12, "blocks", "factory") in world.links
    assert "factory:blocked" in world.labels[12]
    assert 12 not in world.dispatch_walk()


def test_closed_waiter_never_enters_the_issue_snapshot(
    world: support.World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: hydrate() must write only OPEN rows to the run-local snapshot.

    The reconcile branch hydrates blocked-labelled rows so deps reconcile can
    see their body edits; hydrating the merged open+closed rows polluted the
    snapshot, and the projection (which reads `list_issues()`) could then
    apply `factory:blocked` to a CLOSED waiter. Real hydrate path here — the
    fake hydrate used above never writes snapshots.
    """
    # An OPEN blocked-labelled waiter (#7) makes the hydrate `numbers` list
    # non-empty (closed rows carry no labels through `closed_issue_rows`), so
    # real hydrate reaches its snapshot write on either code version — an
    # empty numbers list early-returns before writing, which made the
    # previous version of this test pass vacuously on the broken code too.
    # Pre-fix the merged rows are written, so #5/#6 pollute the snapshot and
    # the projection sees closed waiter #6 (blocker #2 closed, not held) and
    # PUTs a label removal for it; post-fix the snapshot is open-only.
    world.seed([1, 7])
    world.labels[7] = ["factory", "factory:unowned", "factory:blocked"]
    world.closed_numbers = [2, 5, 6]
    for n in (5, 6):
        world.labels[n] = ["factory", "factory:unowned", "factory:blocked"]
    world.links = [
        deps.Link(1, 5, "blocks", "factory"),
        deps.Link(2, 6, "blocks", "factory"),
        deps.Link(1, 7, "blocks", "factory"),
    ]
    world.bodies[1] = ""
    world.bodies[7] = "Blocked by #1"

    def fake_graphql(command: list[str]) -> SimpleNamespace:
        query = next(a for a in command if a.startswith("query="))
        numbers = [int(n) for n in re.findall(r"i(\d+):issue", query)]
        data = {f"i{n}": {"body": world.bodies.get(n, "")} for n in numbers}
        return SimpleNamespace(
            returncode=0, stderr="", stdout=json.dumps({"data": {"repository": data}})
        )

    def hydrate(
        repo: str, kind: str, rows: list[dict[str, Any]], numbers: list[int], run: Any = None
    ) -> int:
        filled: int = _HYDRATE(repo, kind, rows, numbers, run=fake_graphql)
        return filled

    monkeypatch.setattr(support.discovery, "hydrate", hydrate)
    monkeypatch.setattr(world.controller, "hydrate", hydrate)

    world.reconcile()
    assert all(number not in (5, 6) for number, _labels in world.puts)
    assert "factory:blocked" in world.labels.get(5, [])
    assert "factory:blocked" in world.labels.get(6, [])
    snapshot = support.discovery.read_snapshot(world.controller.REPO, "issue")
    assert snapshot is not None
    assert [row["number"] for row in snapshot] == [1, 7]
