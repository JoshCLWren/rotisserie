"""Trimmed bulk scans, one inventory read per pass, and batched detail reads."""

from __future__ import annotations

import importlib
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / ".github" / "scripts"
sys.path.insert(0, str(SCRIPTS))

budget = importlib.import_module("factory_gh_budget")
discovery = importlib.import_module("factory_discovery")

RESET = 1_800_000_000


def load_controller():
    path = SCRIPTS / "factory-work-controller.py"
    spec = importlib.util.spec_from_file_location("budget_paths_controller", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def controller():
    return load_controller()


@pytest.fixture(autouse=True)
def _fresh_process_state():
    budget.forget_probe()
    budget.forget_guard()
    yield
    budget.forget_probe()
    budget.forget_guard()


@pytest.fixture
def inventory(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_DISCOVERY_DIR", str(tmp_path / "run-local"))
    monkeypatch.delenv("FACTORY_DISCOVERY_TARGET", raising=False)
    return tmp_path / "run-local"


def test_bulk_issue_scan_requests_no_body(controller, inventory, monkeypatch):
    """The listing pays for labels and timestamps only; the body is not in the argv."""
    calls: list[list[str]] = []
    hydrated: list[list[int]] = []
    rows = [
        {"number": 11, "title": "eligible", "labels": [{"name": "factory:unowned"}],
         "createdAt": "2026-01-01T00:00:00Z", "updatedAt": "2026-01-01T00:00:00Z"},
        {"number": 12, "title": "done", "labels": [{"name": "factory"}, {"name": "ralph-status:done"}],
         "createdAt": "2026-01-02T00:00:00Z", "updatedAt": "2026-01-02T00:00:00Z"},
        {"number": 13, "title": "blocked", "labels": [{"name": "factory"}, {"name": "factory:blocked"}],
         "createdAt": "2026-01-03T00:00:00Z", "updatedAt": "2026-01-03T00:00:00Z"},
        {"number": 14, "title": "owned", "labels": [{"name": "factory:7"}, {"name": "factory:review"}],
         "createdAt": "2026-01-04T00:00:00Z", "updatedAt": "2026-01-04T00:00:00Z"},
        {"number": 15, "title": "staged", "labels": [{"name": "factory:unowned"}, {"name": "factory:building"}],
         "createdAt": "2026-01-05T00:00:00Z", "updatedAt": "2026-01-05T00:00:00Z"},
        {"number": 16, "title": "in progress", "labels": [{"name": "factory:unowned"}, {"name": "ralph-status:in-progress"}],
         "createdAt": "2026-01-06T00:00:00Z", "updatedAt": "2026-01-06T00:00:00Z"},
    ]

    def gh(args):
        calls.append(list(args))
        return rows

    monkeypatch.setattr(controller, "gh_json", gh)
    monkeypatch.setattr(discovery, "hydrate",
                        lambda repo, kind, found, numbers, run=None: hydrated.append(list(numbers)) or 0)

    controller.list_issues()

    fields = calls[0][calls[0].index("--json") + 1]
    assert fields == "number,state,title,labels,createdAt,updatedAt"
    assert "body" not in fields.split(",")
    # Every row a controller consumer can read a body for is detailed; terminal rows are not.
    # `factory:blocked` without an owner is skipped by label rule before any repair
    # write (and its stored dependency links are kept as unknown), so it is not read.
    assert hydrated == [[11, 14, 15, 16]]


def test_a_manual_only_repair_guard_still_sees_the_body(controller, monkeypatch):
    """Owned/staged rows keep their manual-only hold, so no repair writes to them."""
    writes: list[tuple] = []
    monkeypatch.setattr(controller, "replace_factory_labels",
                        lambda *args, **kwargs: writes.append(args) or True)
    held = {"number": 41, "body": "<!-- factory-execution:manual-only -->",
            "labels": [{"name": "factory:unowned"}, {"name": "factory:building"}]}
    ordinary = {"number": 42, "body": "Ordinary work.",
                "labels": [{"name": "factory:unowned"}, {"name": "factory:building"}]}

    repaired = controller.reconcile_contradictory_labels([held, ordinary], [])

    assert repaired == [42]
    assert [call[0] for call in writes] == [42]


def test_split_checks_still_fire_on_the_hydrated_candidate(controller, inventory, monkeypatch):
    """The size check reads a real body, so an oversized candidate is still asked."""
    row = {"number": 51, "title": "huge",
           "labels": [{"name": "factory:unowned"}],
           "createdAt": "2026-01-01T00:00:00Z", "updatedAt": "2026-01-01T00:00:00Z"}

    def hydrate(repo, kind, rows, numbers, run=None):
        rows[0]["body"] = "x" * 40_000
        return 1

    monkeypatch.setattr(controller, "gh_json", lambda args: [row])
    monkeypatch.setattr(discovery, "hydrate", hydrate)

    issue, = controller.list_issues()
    reason = controller.factory_issue_intake_guard.split_reason(issue, limit=16_000)

    assert reason is not None and "over the 16,000-character limit" in reason


def test_a_blocked_issues_dependency_link_survives_the_body_free_pass(controller, inventory, monkeypatch):
    """The reviewer's case: a blocked row is not hydrated, and its stored link is kept."""
    row = {"number": 13, "title": "blocked",
           "labels": [{"name": "factory"}, {"name": "factory:blocked"},
                      {"name": "factory:unowned"}, {"name": "ralph-status:pending"}],
           "createdAt": "2026-01-01T00:00:00Z", "updatedAt": "2026-01-01T00:00:00Z"}
    hydrated: list[int] = []
    statements: list[object] = []
    (factory_deps,) = [controller.factory_deps]
    monkeypatch.setattr(factory_deps, "read_links", lambda repo: [factory_deps.Link(1, 13, "blocks", "body")])
    monkeypatch.setattr(factory_deps, "_store", lambda: type(
        "Store", (), {"batch": lambda self, rows: statements.extend(rows)})())
    monkeypatch.setattr(controller, "gh_json", lambda args: [row])
    monkeypatch.setattr(discovery, "hydrate", lambda repo, kind, rows, numbers, run=None: hydrated.extend(numbers) or 0)

    rows = controller.list_issues()
    reconciled = factory_deps.reconcile("o/r", rows)

    # The repair skips a blocked row by label rule, so its body is never fetched.
    assert hydrated == [] and "body" not in rows[0]
    # And the store never treats a body-free row as "declares nothing".
    assert reconciled["removed"] == 0 and statements == []


claim_labels = importlib.import_module("factory_claim_label_write")
adopter = importlib.import_module("factory_adopter")


def _issue_row(number, *label_names, body=""):
    return {"number": number, "state": "OPEN", "body": body,
            "labels": [{"name": name} for name in label_names]}


def test_blocked_projection_releases_only_when_no_obligation_or_hold_remains():
    project = claim_labels.blocked_label_projection
    held = {"factory", "factory:unowned", "factory:blocked", "bug"}
    assert project(held, dep_held=False) == ["bug", "factory", "factory:unowned"]
    assert project(held, dep_held=True) is None  # already blocked: kept, no write
    assert project({"factory", "factory:unowned", "bug"}, dep_held=True) == [
        "bug", "factory", "factory:blocked", "factory:unowned"]
    assert project({"factory", "factory:unowned"}, dep_held=False) is None


def test_blocked_projection_never_touches_human_security_owner_or_stage_holds():
    project = claim_labels.blocked_label_projection
    for labels, held_flag in [
            ({"factory:unowned", "factory:blocked", "ralph-status:blocked"}, False),
            ({"factory:unowned", "factory:blocked", "security-review"}, False),
            ({"factory:unowned", "factory:blocked", "needs-human"}, False),
            ({"factory:unowned", "factory:blocked", "wontfix"}, False),
            ({"factory:7", "factory:blocked"}, False),
            ({"factory:unowned", "agent:foo", "factory:blocked"}, False),
            ({"factory:unowned", "factory:ready"}, True)]:
        assert project(labels, dep_held=held_flag) is None
    assert project({"factory:unowned", "factory:blocked"}, dep_held=False, manual_only=True) is None


def test_blocked_label_reconcile_projects_from_live_labels_and_honours_human_marker():
    rows = [
        _issue_row(2, "factory", "factory:unowned", "factory:blocked"),
        _issue_row(3, "factory", "factory:unowned"),
        _issue_row(4, "factory", "factory:unowned", "factory:blocked", "ralph-status:blocked"),
        _issue_row(5, "factory", "factory:unowned", "factory:blocked"),
    ]
    live = {
        2: _issue_row(2, "factory", "factory:unowned", "factory:blocked", "priority:high"),
        3: _issue_row(3, "factory", "factory:unowned", "bug"),
        4: _issue_row(4, "factory", "factory:unowned", "factory:blocked", "ralph-status:blocked"),
        5: _issue_row(5, "factory", "factory:unowned", "factory:blocked"),
    }
    puts: dict[int, list[str]] = {}
    refreshed: list[int] = []

    class Graph:
        def held(self, number):
            return number == 3

    result = claim_labels.reconcile_blocked_labels(
        "o/r", rows, Graph(),
        fetch_target=lambda number: live[number],
        fetch_comment_bodies=lambda number: (
            [f"<!-- {adopter.MARKER_PREFIX}-factory-needs-human-v1:issue-5 -->"] if number == 5 else []),
        put_labels=lambda number, labels: puts.__setitem__(number, labels),
        refresh=lambda number, target: refreshed.append(number),
    )

    assert result == {"released": [2], "applied": [3]}
    # Live-only label preserved exactly; only factory:blocked changed.
    assert puts[2] == ["factory", "factory:unowned", "priority:high"]
    assert puts[3] == ["bug", "factory", "factory:blocked", "factory:unowned"]
    assert 4 not in puts and 5 not in puts  # human holds kept regardless
    assert refreshed == [2, 3]


def _run_controller_reconcile(controller, inventory, monkeypatch, capsys, leases):
    """Drive the real `reconcile` command path with fake gh/store seams.

    Open issue #2's body no longer declares #1; #1 is only visible through
    the closed fetch, and `leases` stands in for the store lease rows.
    Returns (printed dependencies dict, recorded store statements, gh calls).
    """
    calls: list[list[str]] = []
    statements: list[tuple] = []
    bodies = {2: "No longer blocked"}

    def gh(args):
        calls.append(list(args))
        if "closed" in args:
            return [
                {"number": 1, "state": "CLOSED"},
                {"number": 4},  # no state: never treated as closed
                {"number": "x", "state": "CLOSED"},  # unusable number: dropped
            ]
        return [{
            "number": 2, "state": "OPEN", "title": "dependent",
            "labels": [{"name": "factory:unowned"}],
            "createdAt": "2026-01-01T00:00:00Z", "updatedAt": "2026-01-01T00:00:00Z",
        }]

    def hydrate(repo, kind, rows, numbers, run=None):
        filled = 0
        for row in rows:
            if row["number"] in numbers and row["number"] in bodies:
                row["body"] = bodies[row["number"]]
                filled += 1
        return filled

    (factory_deps,) = [controller.factory_deps]
    monkeypatch.setattr(controller, "gh_json", gh)
    monkeypatch.setattr(discovery, "hydrate", hydrate)
    monkeypatch.setattr(controller, "reconcile_stale_leases", lambda: [])
    monkeypatch.setattr(controller, "reconcile_contradictory_labels", lambda: [])
    monkeypatch.setattr(controller, "ledger_enabled", lambda: True)
    lease_store = importlib.import_module("factory_turso_leases")
    monkeypatch.setattr(lease_store, "list_leases", lambda repo: leases)
    monkeypatch.setattr(lease_store.core, "enabled", lambda: True)
    monkeypatch.setattr(
        factory_deps, "read_links", lambda repo: [factory_deps.Link(1, 2, "blocks", "factory")])
    def batch(_self, rows):
        statements.extend(rows)
        # This fixture proves caller wiring, not SQL semantics. Model the
        # successful RETURNING rows from the guarded event and delete.
        results = []
        for sql, params in rows:
            if sql.startswith("INSERT OR IGNORE INTO factory_state_events"):
                results.append([{"id": 1}])
            elif sql.startswith("DELETE FROM factory_dep"):
                results.append([{"src": params["src"]}])
            else:
                results.append([])
        return results

    monkeypatch.setattr(factory_deps, "_store", lambda: type(
        "Store", (), {"batch": batch})())
    monkeypatch.setattr(sys, "argv", ["factory-work-controller.py", "reconcile"])

    assert controller.main() == 0
    printed = json.loads(capsys.readouterr().out)
    return printed["dependencies"], statements, calls


def test_controller_reconcile_releases_when_the_closed_fetch_shows_the_prerequisite(
        controller, inventory, monkeypatch, capsys):
    """#364 wiring: state in the open fetch + bounded closed fetch reach reconcile."""
    dependencies, statements, calls = _run_controller_reconcile(
        controller, inventory, monkeypatch, capsys,
        leases=[{"active": True, "targets": [77]}, {"active": False, "targets": [2]}])

    assert dependencies["released"] == 1
    assert dependencies["released_links"][0]["reason"] == "prerequisite-closed"
    deletes = [
        (sql, params) for sql, params in statements if sql.startswith("DELETE FROM factory_dep")
    ]
    assert len(deletes) == 1
    sql, params = deletes[0]
    assert {key: params[key] for key in ("repo", "src", "dst", "kind")} == {
        "repo": controller.REPO, "src": 1, "dst": 2, "kind": "blocks"}
    assert "RETURNING src" in sql and "event_id = :g_event" in sql
    events = [
        (sql, params) for sql, params in statements
        if sql.startswith("INSERT OR IGNORE INTO factory_state_events")
    ]
    assert len(events) == 1
    assert "factory_lease" in events[0][0]
    assert events[0][1]["e_event_id"] == params["g_event"]
    open_fields = " ".join(calls[0])
    assert "state" in open_fields.split("--json", 1)[1]
    assert any("closed" in call for call in calls)


def test_controller_reconcile_keeps_a_dependent_under_an_active_store_lease(
        controller, inventory, monkeypatch, capsys):
    """#364 wiring: an active store lease row protects the dependent regardless of labels."""
    dependencies, statements, _calls = _run_controller_reconcile(
        controller, inventory, monkeypatch, capsys,
        leases=[{"active": True, "targets": [2]}])

    assert dependencies["released"] == 0
    assert statements == []


def test_one_inventory_read_per_pass(controller, inventory, monkeypatch):
    """A second identical read inside the pass is served from the run-local inventory."""
    calls: list[list[str]] = []

    def gh(args):
        calls.append(list(args))
        return [{"number": 5, "title": "t", "labels": [{"name": "factory:done"}],
                 "createdAt": "", "updatedAt": ""}]

    monkeypatch.setattr(controller, "gh_json", gh)
    monkeypatch.setattr(discovery, "hydrate", lambda *args, **kwargs: 0)

    first = controller.list_issues()
    second = controller.list_issues()

    assert first == second and len(calls) == 1


def test_hydrate_batches_bodies_once_and_keeps_them(inventory):
    """Detail reads are batched and written back, so the next process reuses them."""
    asked: list[list[str]] = []
    rows = [{"number": number, "title": "t", "labels": []} for number in (1, 2, 3)]
    discovery._write_snapshot("o/r", "issue", rows)

    def run(command):
        asked.append(command)
        return subprocess.CompletedProcess(
            command, 0, json.dumps({"data": {"repository": {
                "i1": {"body": "one"}, "i2": {"body": "two"}, "i3": {"body": None}}}}), "")

    assert discovery.hydrate("o/r", "issue", rows, [1, 2, 3], run=run) == 3
    assert len(asked) == 1 and "api" in asked[0] and "graphql" in asked[0]
    assert [row["body"] for row in rows] == ["one", "two", ""]
    # The answer is in this job's inventory: a later process reads no body again.
    assert [row["body"] for row in discovery.read_snapshot("o/r", "issue") or []] == ["one", "two", ""]
    assert discovery.hydrate("o/r", "issue", rows, [1, 2, 3], run=run) == 0
    assert len(asked) == 1
