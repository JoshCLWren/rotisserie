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
    ]

    def gh(args):
        calls.append(list(args))
        return rows

    monkeypatch.setattr(controller, "gh_json", gh)
    monkeypatch.setattr(discovery, "hydrate",
                        lambda repo, kind, found, numbers, run=None: hydrated.append(list(numbers)) or 0)

    controller.list_issues()

    fields = calls[0][calls[0].index("--json") + 1]
    assert fields == "number,title,labels,createdAt,updatedAt"
    assert "body" not in fields.split(",")
    # Only the row a decision can reach is detailed; terminal rows are never fetched.
    assert hydrated == [[11]]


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
