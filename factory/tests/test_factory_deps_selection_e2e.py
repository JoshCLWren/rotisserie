"""End-to-end selection proof for #364: reconcile -> label projection -> dispatch walk.

Drives the real controller ``reconcile`` command (closed fetch + store leases
+ deps reconcile + blocked-label projection) and the real ``assign_from_pool``
candidate walk, with only the gh/store seams faked (the #588 pattern). No
manual label edits: every label change below comes from the projection.
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import re
import sys
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import factory_deps as deps
import factory_state_operations
import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / ".github" / "scripts"
sys.path.insert(0, str(SCRIPTS))

discovery = importlib.import_module("factory_discovery")
_REAL_HYDRATE = discovery.hydrate
claim_labels = importlib.import_module("factory_claim_label_write")
lease_store = importlib.import_module("factory_turso_leases")


def load_controller() -> Any:
    spec = importlib.util.spec_from_file_location(
        "selection_e2e_controller", SCRIPTS / "factory-work-controller.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def controller() -> Any:
    return load_controller()


class World:
    """Fake gh + store state shared by the reconcile and selection paths."""

    def __init__(
        self,
        controller: Any,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        tmp_path: Path,
    ) -> None:
        self.controller = controller
        self.monkeypatch = monkeypatch
        self.capsys = capsys
        self.tmp_path = tmp_path
        self.step = 0
        self.bodies: dict[int, str] = {}
        self.labels: dict[int, list[str]] = {}
        self.open_numbers: list[int] = []
        self.closed_numbers: list[int] = []
        self.links: list[deps.Link] = []
        self.leases: list[dict[str, Any]] = []
        self.puts: list[tuple[int, list[str]]] = []
        self.walked: list[int] = []
        self._install()
        self._discovery_dir()

    def _install(self) -> None:
        mp = self.monkeypatch
        c = self.controller
        mp.setattr(c, "gh_json", self._gh)
        mp.setattr(c, "list_prs", lambda: [])
        mp.setattr(c, "reconcile_stale_leases", lambda: [])
        mp.setattr(c, "reconcile_contradictory_labels", lambda: [])
        mp.setattr(c, "ledger_enabled", lambda: True)
        mp.setattr(c, "load_no_diff_attempt_records", lambda **_: [])
        mp.setattr(c, "rotisserie_issue_intake", lambda *_a, **_k: None)
        mp.setattr(c, "resolve_review_head_contributors", lambda rows, _p: rows)
        mp.setattr(c, "order_candidates_for_worker", self._order)
        mp.setattr(c, "candidate_is_live_executable", lambda _c: False)
        mp.setattr(c, "external_wip_count", lambda *_a, **_k: 0)
        mp.setattr(c.factory_issue_intake_guard, "request_splits_gh", lambda *_: None)
        mp.setattr(discovery, "hydrate", self._hydrate)
        mp.setattr(c, "hydrate", self._hydrate)
        mp.setattr(claim_labels, "run", self._claim_run)
        mp.setattr(claim_labels.recovery_fence, "reserve", lambda _r, _n: nullcontext(lambda: True))
        mp.setattr(deps, "read_links", lambda _repo: list(self.links))
        mp.setattr(deps, "stored", lambda _repo: list(self.links))
        mp.setattr(deps, "_store", lambda: self)
        mp.setattr(lease_store, "list_leases", lambda _repo: self.leases)
        mp.setattr(lease_store.core, "enabled", lambda: True)
        mp.setattr(factory_state_operations, "holds", lambda *_a: {})
        mp.setenv("FACTORY_JEV_RANKING_FILE", "")
        mp.delenv("FACTORY_DISCOVERY_TARGET", raising=False)

    def _discovery_dir(self) -> None:
        self.monkeypatch.setenv("FACTORY_DISCOVERY_DIR", str(self.tmp_path / f"step{self.step}"))

    def _gh(self, args: list[str]) -> Any:
        if "closed" in args:
            return [
                {
                    "number": n,
                    "state": "CLOSED",
                    "labels": [{"name": x} for x in self.labels.get(n, [])],
                }
                for n in self.closed_numbers
            ]
        return [
            {
                "number": n,
                "state": "OPEN",
                "title": f"Issue {n}",
                "labels": [{"name": x} for x in self.labels.get(n, [])],
                "createdAt": "2026-01-01T00:00:00Z",
                "updatedAt": "2026-01-01T00:00:00Z",
            }
            for n in self.open_numbers
        ]

    def _hydrate(
        self, repo: str, kind: str, rows: list[dict[str, Any]], numbers: list[int], run: Any = None
    ) -> int:
        filled = 0
        for row in rows:
            if row["number"] in numbers:
                row["body"] = self.bodies.get(int(row["number"]), "")
                filled += 1
        return filled

    def _claim_run(
        self, args: list[str], input_json: Any = None, check: bool = True, timeout: Any = None
    ) -> str:
        if "--paginate" in args:
            return "[]"
        if args[:3] == ["api", "--method", "PUT"]:
            number = int(str(args[3]).rsplit("/", 2)[-2])
            labels = list(input_json["labels"])
            self.labels[number] = labels
            self.puts.append((number, labels))
            return ""
        number = int(str(args[1]).rsplit("/", 1)[-1])
        return json.dumps(
            {
                "number": number,
                "state": "open",
                "body": self.bodies.get(number, ""),
                "labels": [{"name": x} for x in self.labels.get(number, [])],
            }
        )

    def batch(self, statements: list[tuple[str, dict[str, Any]]]) -> list[list[dict[str, Any]]]:
        results: list[list[dict[str, Any]]] = []
        for sql, params in statements:
            if sql.startswith("DELETE FROM factory_dep"):
                origin = None
                if "origin = 'body'" in sql:
                    origin = "body"
                elif "origin = 'factory'" in sql:
                    origin = "factory"
                before = len(self.links)
                self.links[:] = [
                    link
                    for link in self.links
                    if not (
                        link.src == params["src"]
                        and link.dst == params["dst"]
                        and link.kind == params["kind"]
                        and (origin is None or link.origin == origin)
                    )
                ]
                results.append([{"src": params["src"]}] if len(self.links) < before else [])
            elif "INSERT INTO factory_dep" in sql:
                origin = "body" if "'body'" in sql else "factory"
                link = deps.Link(params["src"], params["dst"], params["kind"], origin)
                if link not in self.links:
                    self.links.append(link)
                results.append([{"src": params["src"]}])
            else:
                results.append([])
        return results

    def _order(self, rows: list[Any], _worker: str) -> list[Any]:
        self.walked = [candidate.number for candidate in rows]
        return rows

    def reconcile(self) -> dict[str, Any]:
        self.step += 1
        self._discovery_dir()
        self.monkeypatch.setattr(sys, "argv", ["factory-work-controller.py", "reconcile"])
        assert self.controller.main() == 0
        lines = [line for line in self.capsys.readouterr().out.splitlines() if line.strip()]
        parsed: dict[str, Any] = json.loads(lines[-1])
        return parsed

    def dispatch_walk(self) -> list[int]:
        self.walked = []
        assert self.controller.assign_from_pool("6", batch_reconciled=True) is None
        return list(self.walked)

    def seed(self, numbers: list[int]) -> None:
        self.open_numbers = list(numbers)
        for n in numbers:
            self.labels.setdefault(n, ["factory", "factory:unowned"])
            self.bodies.setdefault(n, "")


@pytest.fixture
def world(
    controller: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> World:
    return World(controller, monkeypatch, capsys, tmp_path)


def test_body_edge_held_then_released_by_prerequisite_closure_becomes_selectable(
    world: World,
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


def test_sibling_factory_edge_released_by_body_edit_becomes_selectable(world: World) -> None:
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


def test_operator_edge_holds_after_body_removal_and_survives_closure(world: World) -> None:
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


def test_leased_dependent_is_neither_released_nor_selected(world: World) -> None:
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
    world: World, monkeypatch: pytest.MonkeyPatch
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
        filled: int = _REAL_HYDRATE(repo, kind, rows, numbers, run=fake_graphql)
        return filled

    monkeypatch.setattr(discovery, "hydrate", hydrate)
    monkeypatch.setattr(world.controller, "hydrate", hydrate)

    world.reconcile()
    assert all(number not in (5, 6) for number, _labels in world.puts)
    assert "factory:blocked" in world.labels.get(5, [])
    assert "factory:blocked" in world.labels.get(6, [])
    snapshot = discovery.read_snapshot(world.controller.REPO, "issue")
    assert snapshot is not None
    assert [row["number"] for row in snapshot] == [1, 7]
