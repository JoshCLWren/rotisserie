"""The contradiction sweep routes only genuinely unheld open PRs to review."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / ".github" / "scripts"


@pytest.fixture(scope="module")
def controller() -> ModuleType:
    sys.path.insert(0, str(SCRIPTS))
    spec = importlib.util.spec_from_file_location(
        "factory_work_controller_unstaged", SCRIPTS / "factory-work-controller.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def pr(*names: str, **fields: Any) -> dict[str, Any]:
    return {
        "number": 21,
        "state": "open",
        "draft": False,
        "body": "",
        "labels": [{"name": name} for name in names],
        "pull_request": {},
        **fields,
    }


@pytest.fixture
def harness(controller: ModuleType, monkeypatch: pytest.MonkeyPatch):
    """Run the real replacement path, with GitHub and the stage store faked."""
    import factory_state_ledger as ledger
    import factory_turso_stage

    state: dict[str, Any] = {"live": pr("factory", "factory:unowned"), "writes": []}
    monkeypatch.setattr(controller, "target_json", lambda n: dict(state["live"]))
    monkeypatch.setattr(
        controller, "live_pr_state", lambda n: dict(state.get("pr_live", state["live"]))
    )
    monkeypatch.setattr(controller, "refresh_discovery_after_label_change", lambda *args: None)
    monkeypatch.setattr(ledger, "enabled", lambda: True)
    monkeypatch.setattr(ledger, "leased_issue_numbers", lambda repo: state.get("leased", set()))
    monkeypatch.setattr(
        factory_turso_stage,
        "read_projection_facts",
        lambda repo: (state.get("held", {}), state.get("stages", {})),
    )

    def write(args: list[str], *, input_json: dict[str, Any], **kw: Any) -> str:
        assert args == [
            "api",
            "--method",
            "PUT",
            f"repos/{controller.REPO}/issues/21/labels",
            "--input",
            "-",
        ]
        state["writes"].append(input_json["labels"])
        state["live"]["labels"] = [{"name": name} for name in input_json["labels"]]
        return "{}"

    monkeypatch.setattr(controller, "run_gh", write)
    return state


@pytest.mark.parametrize(
    "initial", [("factory", "factory:unowned"), ("factory", "via:chatgpt/astra")]
)
def test_routes_unstaged_pr_and_second_pass_is_noop(controller, harness, initial) -> None:
    harness["live"] = pr(*initial)
    assert controller.reconcile_contradictory_labels([], [dict(harness["live"])]) == [21]
    expected = set(initial) | {"factory:unowned", "factory:review"}
    assert [set(labels) for labels in harness["writes"]] == [expected]
    assert controller.reconcile_contradictory_labels([], [dict(harness["live"])]) == []
    assert len(harness["writes"]) == 1


def test_issue_same_labels_unchanged(controller, harness) -> None:
    item = pr("factory", "factory:unowned")
    assert controller.reconcile_contradictory_labels([item], []) == []
    assert harness["writes"] == []


@pytest.mark.parametrize(
    "item",
    [
        pr("factory", "factory:unowned", draft=True),
        pr("factory", "factory:unowned", draft=None),
        pr("factory", "factory:unowned", body="<!-- factory-execution:manual-only -->"),
        pr("factory", "factory:unowned", "agent:worker"),
        pr("factory", "factory:unowned", "factory:blocked"),
        pr("factory", "factory:unowned", "factory:parked"),
        pr("factory", "factory:local"),
        pr("factory", "factory:42"),
        pr("factory", "factory:claimed"),
        pr("factory:unowned"),
        pr("bug"),
        pr("factory", "factory:unowned", "needs-human"),
        pr("factory", "factory:unowned", "factory:migration-wait"),
        pr("factory", "factory:unowned", "factory:cooling"),
        pr("factory", "factory:unowned", "factory:duplicate"),
        pr("factory", "factory:unowned", "factory:review"),
        pr("factory", "factory:unowned", state="closed"),
    ],
)
def test_held_prs_unchanged(controller, harness, item) -> None:
    harness["live"] = item
    assert controller.reconcile_contradictory_labels([], [item]) == []
    assert harness["writes"] == []


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("leased", {21}),
        ("leased", {4}),
        ("held", {21: [{"active": True}]}),
        ("stages", {21: ("factory:ci", "recorded")}),
        ("stages", {21: (None, "recorded")}),
        ("stages", {21: ("factory:review", "inferred")}),
    ],
)
def test_store_protects_live_claims_and_existing_stage(controller, harness, key, value) -> None:
    harness["live"]["body"] = "Closes #4"
    harness[key] = value
    assert controller.reconcile_contradictory_labels([], [dict(harness["live"])]) == []
    assert not harness["writes"]


@pytest.mark.parametrize(
    "fresh",
    [
        pr("factory", "factory:claimed"),
        pr("factory", "factory:unowned", "factory:review"),
        pr("factory", "factory:unowned", draft=True),
        pr("factory", "factory:unowned", state="closed"),
        pr("factory", "factory:unowned", body="manual-only"),
    ],
)
def test_live_drift_prevents_mutation(controller, harness, fresh) -> None:
    old = dict(harness["live"])
    harness["pr_live"] = fresh
    assert controller.reconcile_contradictory_labels([], [old]) == []
    assert not harness["writes"]


def test_unknown_store_read_never_writes(controller, harness, monkeypatch) -> None:
    import factory_turso_stage

    def fail(repo: str):
        raise RuntimeError("unavailable")

    monkeypatch.setattr(factory_turso_stage, "read_projection_facts", fail)
    with pytest.raises(RuntimeError, match="unavailable"):
        controller.reconcile_contradictory_labels([], [dict(harness["live"])])
    assert not harness["writes"]
