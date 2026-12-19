"""Shared fake gh/store world for the #364 reconcile -> selection proofs.

Drives the real controller ``reconcile`` command (closed fetch + store leases
+ deps reconcile + blocked-label projection) and the real ``assign_from_pool``
candidate walk, with only the gh/store seams faked (the #588 pattern). Every
label change in these tests comes from the projection, never a manual edit.
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import sys
from contextlib import nullcontext
from pathlib import Path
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
        self.body_free: set[int] = set()
        self.denied_fences: set[int] = set()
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
        mp.setattr(claim_labels.recovery_fence, "reserve", self._reserve)
        mp.setattr(deps, "read_links", lambda _repo: list(self.links))
        mp.setattr(deps, "stored", lambda _repo: list(self.links))
        mp.setattr(deps, "_store", lambda: self)
        mp.setattr(lease_store, "list_leases", lambda _repo: self.leases)
        mp.setattr(lease_store.core, "enabled", lambda: True)
        mp.setattr(factory_state_operations, "holds", lambda *_a: {})
        mp.setenv("FACTORY_JEV_RANKING_FILE", "")
        mp.delenv("FACTORY_DISCOVERY_TARGET", raising=False)

    def _reserve(self, _repo: str, number: int) -> Any:
        return nullcontext(lambda: number not in self.denied_fences)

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
            number = int(row["number"])
            if number in numbers and number not in self.body_free:
                row["body"] = self.bodies.get(number, "")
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
        return json.loads(lines[-1])

    def dispatch_walk(self) -> list[int]:
        self.walked = []
        assert self.controller.assign_from_pool("6", batch_reconciled=True) is None
        return list(self.walked)

    def seed(self, numbers: list[int]) -> None:
        self.open_numbers = list(numbers)
        for n in numbers:
            self.labels.setdefault(n, ["factory", "factory:unowned"])
            self.bodies.setdefault(n, "")
