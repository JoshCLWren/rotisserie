"""Dependency links: body parsing, blocker semantics, cycles and the store table."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import factory_deps as deps
import pytest
import scripts.factory_eligibility as eligibility

from tests import turso_support as support


@pytest.fixture(params=support.kinds())
def store(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    with support.bound(request.param, tmp_path / "state.sqlite", monkeypatch) as (db, repo):
        yield db, repo


def issue(
    number: int, body: str = "", *, state: str = "OPEN", labels: list[Any] | None = None
) -> dict[str, Any]:
    row: dict[str, Any] = {"number": number, "state": state, "body": body}
    if labels is not None:
        row["labels"] = labels
    return row


def test_anchored_body_lines_declare_blockers_and_casual_mentions_do_not() -> None:
    assert deps.body_links(5, "Blocked by #3") == {deps.Link(3, 5, "blocks", "body")}
    assert {found.src for found in deps.body_links(5, "Depends on #1 and #2, see #9")} == {1, 2}
    assert deps.body_links(5, "Blocked by the flaky test in #9") == set()
    assert deps.body_links(5, "Related to #4; mentions #6") == set()
    assert deps.body_links(5, "Depends on #5") == set()


def test_fenced_code_examples_never_declare_dependencies() -> None:
    """Dependency syntax quoted as an example in a fence is prose."""
    assert eligibility.parse_declared_dependencies(
        "Example:\n\n```\nBlocked by #19\n```\n"
    ) == set()
    assert eligibility.parse_declared_dependencies(
        "Docs:\n\n```markdown\n## Dependencies\n\n- #19\n```\n"
    ) == set()
    assert eligibility.parse_declared_dependencies(
        "Depends on #20.\n\n```\nDepends on #19\n```\n"
    ) == {20}


def test_only_open_blockers_hold_and_children_inherit_their_parents_blockers() -> None:
    links = [
        deps.Link(1, 2, "blocks"),
        deps.Link(10, 11, "parent-child"),
        deps.Link(3, 10, "blocks"),
        deps.Link(7, 8, "related"),
        deps.Link(9, 2, "blocks"),
    ]
    graph = deps.Graph(links, {1, 2, 3, 7, 8, 10, 11})
    assert graph.blockers(2) == (1,)
    assert graph.blockers(11) == (3,)
    assert graph.blockers(10) == (3, 11)
    assert graph.blockers(8) == ()
    assert deps.Graph(links, {2, 10, 11}).blockers(11) == ()


def test_a_tracking_parent_waits_for_its_children_and_never_blocks_them() -> None:
    links = [
        deps.Link(10, 11, "parent-child"),
        deps.Link(10, 12, "parent-child"),
        deps.Link(11, 10, "blocks"),
        deps.Link(12, 10, "blocks"),
        deps.Link(11, 12, "blocks"),
        deps.Link(20, 10, "blocks"),
    ]
    graph = deps.Graph(links, {10, 11, 12, 20})
    assert graph.blockers(11) == (20,)
    assert graph.blockers(12) == (11, 20)
    assert graph.blockers(10) == (11, 12, 20)
    assert graph.cycles() == ()
    assert deps.Graph(links, {10, 11, 12}).blockers(11) == ()


def test_a_cycle_declared_in_bodies_is_reported_and_its_members_are_held() -> None:
    rows = [issue(1, "Blocked by #3"), issue(2, "Blocked by #1"), issue(3, "Depends on #2")]
    rows.append(issue(4, "Blocked by #1"))
    graph = deps.graph(rows)
    assert graph.cycles() == ((1, 3, 2),)
    assert graph.held(1) and graph.held(2) and graph.held(3)
    assert graph.reason(2).startswith("in a dependency cycle: #1 -> #3 -> #2 -> #1")
    assert graph.reason(4) == "blocked by open #1"


def test_a_long_chain_and_a_parent_loop_terminate() -> None:
    chain = [deps.Link(n, n + 1, "blocks") for n in range(1, 3000)]
    graph = deps.Graph(chain, range(1, 3001))
    assert graph.blockers(3000) == (2999,)
    assert graph.cycles() == ()
    loop = deps.Graph([deps.Link(1, 2, "parent-child"), deps.Link(2, 1, "parent-child")], {1, 2})
    assert loop.blockers(1) == (2,) and loop.cycles() == ((1, 2),)


def test_add_refuses_a_link_that_closes_a_cycle_and_reports_existing_links(store: Any) -> None:
    _db, repo = store
    assert deps.add(repo, "issue:1", "issue:2", "blocks") == "added"
    assert deps.add(repo, 2, 3, "parent-child") == "added"
    assert deps.add(repo, 1, 2, "blocks") == "exists"
    assert deps.add(repo, 3, 2, "blocks") == "added"
    with pytest.raises(deps.DependencyCycle):
        deps.add(repo, 2, 1, "blocks")
    with pytest.raises(deps.DependencyCycle):
        deps.add(repo, 3, 2, "parent-child")
    assert deps.add(repo, 2, 1, "related") == "added"
    with pytest.raises(deps.DependencyCycle):
        deps.add(repo, 4, 4, "blocks")
    with pytest.raises(ValueError):
        deps.add(repo, 1, 5, "waits-for")
    assert deps.blockers(repo, "issue:2", open_numbers={1, 2, 3}) == [1, 3]
    assert deps.blockers(repo, 3, open_numbers={1, 2, 3}) == [1]
    assert deps.remove(repo, 1, 2, "blocks") is True
    assert deps.remove(repo, 1, 2, "blocks") is False


def test_reconcile_mirrors_bodies_keeps_factory_links_and_writes_only_a_change(
    store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    db, repo = store
    deps.add(repo, 7, 2, "blocks")
    first = deps.reconcile(repo, [issue(2, "Blocked by #1"), issue(3, "Depends on #2")])
    assert (first["added"], first["removed"], first["cycles"]) == (2, 0, [])
    writes: list[int] = []
    original = db.batch
    monkeypatch.setattr(db, "batch", lambda statements: writes.append(1) or original(statements))
    again = deps.reconcile(repo, [issue(2, "Blocked by #1"), issue(3, "Depends on #2")])
    assert (again["added"], again["removed"], writes) == (0, 0, [])
    later = deps.reconcile(repo, [issue(2, "No longer blocked"), issue(3, "Blocked by #2")])
    assert (later["added"], later["removed"]) == (0, 1)
    stored = {(found.src, found.dst, found.kind, found.origin) for found in deps.read_links(repo)}
    assert stored == {(7, 2, "blocks", "factory"), (2, 3, "blocks", "body")}


def test_reconcile_reports_a_body_cycle(store: Any) -> None:
    _db, repo = store
    found = deps.reconcile(repo, [issue(1, "Blocked by #2"), issue(2, "Blocked by #1")])
    assert found["cycles"] == [[1, 2]]


def test_reconcile_keeps_body_links_of_rows_without_a_hydrated_body(store: Any) -> None:
    """A body-free inventory row is unknown, never "declares nothing": no data loss."""
    _db, repo = store
    deps.reconcile(repo, [issue(1, ""), issue(2, "Depends on #1")])
    assert deps.blockers(repo, 2, open_numbers={1, 2}) == [1]

    # The next pass only hydrated the rows it decided on; row 2 has no body key.
    found = deps.reconcile(repo, [issue(1, ""), {"number": 2, "state": "OPEN"}])
    assert (found["added"], found["removed"]) == (0, 0)
    assert deps.blockers(repo, 2, open_numbers={1, 2}) == [1]

    # Hydrating the same row again proves the declaration is genuinely gone.
    removed = deps.reconcile(repo, [issue(1, ""), issue(2, "No longer blocked")])
    assert (removed["added"], removed["removed"]) == (0, 1)
    assert deps.blockers(repo, 2, open_numbers={1, 2}) == []


def _split_siblings(repo: str) -> None:
    """Parent 10 with children 11/12; the factory holds 12 behind sibling 11."""
    deps.add(repo, 10, 11, "parent-child")
    deps.add(repo, 10, 12, "parent-child")
    deps.add(repo, 11, 12, "blocks")


def test_reconcile_releases_factory_sibling_block_when_the_body_edge_is_removed(
    store: Any,
) -> None:
    """#364: removing the anchored edge from a split child releases its factory sibling link."""
    db, repo = store
    _split_siblings(repo)
    live = deps.reconcile(repo, [issue(11), issue(12, "Blocked by #11")])
    assert live["released"] == 0
    assert deps.blockers(repo, 12, open_numbers={11, 12}) == [11]

    removed = deps.reconcile(
        repo,
        [issue(11), issue(12, "No technical dependency on #11.")],
    )
    assert removed["released"] == 1
    assert removed["released_links"] == [
        {"src": 11, "dst": 12, "kind": "blocks", "origin": "factory",
         "reason": "sibling-body-removed"}
    ]
    assert deps.blockers(repo, 12, open_numbers={11, 12}) == []
    events = db.read(
        "SELECT detail FROM factory_state_events WHERE repo = :repo"
        " AND event_type = 'dependency_released'",
        {"repo": repo},
    )
    assert len(events) == 1
    assert json.loads(events[0]["detail"])["reason"] == "sibling-body-removed"


def test_reconcile_keeps_factory_sibling_block_while_it_is_live_or_unknown(store: Any) -> None:
    """A live body edge keeps the factory link; a body-free row proves nothing."""
    _db, repo = store
    _split_siblings(repo)
    live = deps.reconcile(repo, [issue(11), issue(12, "Blocked by:\n- #11")])
    assert live["released"] == 0
    unknown = deps.reconcile(repo, [issue(11), {"number": 12, "state": "OPEN"}])
    assert unknown["released"] == 0
    assert deps.blockers(repo, 12, open_numbers={11, 12}) == [11]


def test_reconcile_releases_a_mixed_factory_edge_only_when_every_origin_is_satisfied(
    store: Any,
) -> None:
    """Body removal alone does not release an independent factory link; closure does."""
    _db, repo = store
    deps.add(repo, 1, 2, "blocks")  # factory origin; the body below adds the body origin.
    live = deps.reconcile(repo, [issue(1), issue(2, "Blocked by #1")])
    assert live["released"] == 0

    body_gone = deps.reconcile(repo, [issue(1), issue(2, "No longer blocked")])
    assert body_gone["released"] == 0
    assert deps.blockers(repo, 2, open_numbers={1, 2}) == [1]

    satisfied = deps.reconcile(
        repo, [issue(1, state="CLOSED"), issue(2, "No longer blocked")]
    )
    assert satisfied["released"] == 1
    assert satisfied["released_links"][0]["reason"] == "prerequisite-closed"
    assert deps.blockers(repo, 2, open_numbers={2}) == []


def test_reconcile_leaves_a_leased_dependent_untouched(store: Any) -> None:
    """A live lease (explicit or by owner label) defers the release to a later pass."""
    db, repo = store
    _split_siblings(repo)
    by_number = deps.reconcile(
        repo, [issue(11), issue(12, "No longer blocked")], leased_numbers={12}
    )
    assert by_number["released"] == 0
    by_label = deps.reconcile(
        repo,
        [issue(11), issue(12, "No longer blocked", labels=[{"name": "factory:7"}])],
    )
    assert by_label["released"] == 0
    assert deps.blockers(repo, 12, open_numbers={11, 12}) == [11]
    gone = deps.reconcile(repo, [issue(11), issue(12, "No longer blocked")])
    assert gone["released"] == 1
    # The deferred releases above recorded no audit event; the real one records exactly one.
    assert support.count(
        db,
        "SELECT COUNT(*) AS n FROM factory_state_events WHERE repo = :repo"
        " AND event_type = 'dependency_released'",
        repo=repo,
    ) == 1


def test_operator_edge_survives_body_removal_and_prerequisite_closure(store: Any) -> None:
    """An explicit operator edge is never auto-released by reconciliation."""
    _db, repo = store
    assert deps.add(repo, 1, 2, "blocks", origin="operator") == "added"
    live = deps.reconcile(repo, [issue(1), issue(2, "Blocked by #1")])
    assert live["released"] == 0
    body_gone = deps.reconcile(repo, [issue(1), issue(2, "No longer blocked")])
    assert body_gone["released"] == 0
    assert deps.blockers(repo, 2, open_numbers={1, 2}) == [1]
    closed = deps.reconcile(repo, [issue(1, state="CLOSED"), issue(2, "No longer blocked")])
    assert closed["released"] == 0
    # A closed prerequisite holds nothing, but the operator row itself remains.
    assert deps.blockers(repo, 2, open_numbers={2}) == []
    assert {(f.src, f.dst, f.kind, f.origin) for f in deps.read_links(repo)} == {
        (1, 2, "blocks", "operator")}


def test_mixed_body_and_operator_edge_is_held_by_the_operator_origin_alone(store: Any) -> None:
    """Operator supersedes body/factory for the same edge; body removal then changes nothing."""
    _db, repo = store
    deps.add(repo, 1, 2, "blocks")
    deps.reconcile(repo, [issue(1), issue(2, "Blocked by #1")])
    deps.add(repo, 1, 2, "blocks", origin="operator")
    assert {(f.src, f.dst, f.kind, f.origin) for f in deps.read_links(repo)} == {
        (1, 2, "blocks", "operator")}
    removed = deps.reconcile(repo, [issue(1), issue(2, "No longer blocked")])
    assert removed["released"] == 0 and removed["removed"] == 0
    assert deps.blockers(repo, 2, open_numbers={1, 2}) == [1]
    # A factory write afterwards must not downgrade the operator decision.
    assert deps.add(repo, 1, 2, "blocks") == "exists"
    assert deps.read_links(repo)[0].origin == "operator"


def test_operator_removal_is_explicit_and_audited(store: Any) -> None:
    db, repo = store
    deps.add(repo, 1, 2, "blocks", origin="operator")
    with pytest.raises(deps.DependencyCycle):
        deps.add(repo, 2, 1, "blocks", origin="operator")
    assert deps.remove(repo, 1, 2, "blocks") is False  # unqualified remove spares operator rows
    assert deps.remove(repo, 1, 2, "blocks", origin="body") is False
    assert deps.blockers(repo, 2, open_numbers={1, 2}) == [1]
    assert deps.remove(repo, 1, 2, "blocks", origin="operator") is True
    assert deps.remove(repo, 1, 2, "blocks", origin="operator") is False
    events = db.read(
        "SELECT detail FROM factory_state_events WHERE repo = :repo"
        " AND event_type = 'dependency_released'",
        {"repo": repo},
    )
    assert len(events) == 1
    detail = json.loads(events[0]["detail"])
    assert detail["reason"] == "operator-removed" and detail["origin"] == "operator"


def test_noop_operator_removal_writes_no_audit_event(store: Any) -> None:
    """A removal that deletes nothing must not fabricate an operator audit event."""
    db, repo = store
    assert deps.remove(repo, 1, 2, "blocks", origin="operator") is False
    deps.add(repo, 1, 2, "blocks")  # factory row: wrong-origin removal is also a no-op
    assert deps.remove(repo, 1, 2, "blocks", origin="operator") is False
    assert support.count(
        db,
        "SELECT COUNT(*) AS n FROM factory_state_events WHERE repo = :repo"
        " AND event_type = 'dependency_released'",
        repo=repo,
    ) == 0


def test_operator_removal_audit_survives_a_prior_reconcile_release_for_the_same_pair(
    store: Any,
) -> None:
    """Operator-removal audit lives in its own event-id namespace (no collision)."""
    db, repo = store
    deps.add(repo, 10, 11, "parent-child")
    deps.add(repo, 10, 12, "parent-child")
    deps.add(repo, 11, 12, "blocks")
    deps.reconcile(repo, [issue(11), issue(12, "Blocked by #11")])
    released = deps.reconcile(repo, [issue(11), issue(12, "No longer blocked")])
    assert released["released"] == 1  # reconcile-release audit for 11->12 now exists

    deps.add(repo, 11, 12, "blocks", origin="operator")
    assert deps.remove(repo, 11, 12, "blocks", origin="operator") is True
    events = db.read(
        "SELECT detail FROM factory_state_events WHERE repo = :repo"
        " AND event_type = 'dependency_released' ORDER BY id",
        {"repo": repo},
    )
    assert len(events) == 2
    details = [json.loads(row["detail"]) for row in events]
    assert {d["reason"] for d in details} == {"sibling-body-removed", "operator-removed"}
    assert details[0]["event_id"].startswith("dep-release:")
    assert details[1]["event_id"].startswith("dep-operator-remove:")


def test_operator_upgrade_blocked_by_a_body_cycle_is_refused_explicitly(store: Any) -> None:
    """A cycle-blocked operator upgrade raises instead of silently returning "exists"."""
    _db, repo = store
    deps.reconcile(repo, [issue(1, "Blocked by #2"), issue(2, "Blocked by #1")])
    with pytest.raises(deps.DependencyCycle):
        deps.add(repo, 1, 2, "blocks", origin="operator")
    assert {(f.src, f.dst, f.origin) for f in deps.read_links(repo)} == {
        (1, 2, "body"), (2, 1, "body")}


def test_each_genuine_operator_removal_gets_its_own_audit_event(store: Any) -> None:
    """Remove -> re-add -> remove: two genuine removals, two distinct audit events."""
    db, repo = store
    for _ in range(2):
        assert deps.add(repo, 1, 2, "blocks", origin="operator") in ("added", "exists")
        assert deps.remove(repo, 1, 2, "blocks", origin="operator") is True
    events = db.read(
        "SELECT detail FROM factory_state_events WHERE repo = :repo"
        " AND event_type = 'dependency_released' ORDER BY id",
        {"repo": repo},
    )
    assert len(events) == 2
    ids = [json.loads(row["detail"])["event_id"] for row in events]
    assert ids[0] != ids[1]
    assert all(i.startswith("dep-operator-remove:") for i in ids)


def test_operator_removal_audit_failure_leaves_the_edge_undeleted(
    store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Delete+audit are one batch: an audit failure rolls the removal back."""
    db, repo = store
    deps.add(repo, 1, 2, "blocks", origin="operator")
    original = db.batch

    def failing(statements: Any) -> Any:
        if any("factory_state_events" in sql and "INSERT" in sql for sql, _params in statements):
            raise RuntimeError("audit store unavailable")
        return original(statements)

    monkeypatch.setattr(db, "batch", failing)
    with pytest.raises(RuntimeError):
        deps.remove(repo, 1, 2, "blocks", origin="operator")
    monkeypatch.setattr(db, "batch", original)
    assert {(f.src, f.dst, f.origin) for f in deps.read_links(repo)} == {(1, 2, "operator")}
    assert support.count(
        db,
        "SELECT COUNT(*) AS n FROM factory_state_events WHERE repo = :repo"
        " AND event_type = 'dependency_released'",
        repo=repo,
    ) == 0


def test_stored_holds_nothing_when_the_store_is_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FACTORY_TURSO_URL", raising=False)
    monkeypatch.delenv("FACTORY_STATE_SQLITE", raising=False)
    assert deps.stored("o/r") == []
