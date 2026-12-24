"""Park/unpark planning never writes labels and never infers missing leases are clear."""

import json

import pytest
from test_factory_console import FakeGitHub, fake, invoke  # type: ignore[import-not-found]

from rotisserie.factory_console.github import Obj
from rotisserie.factory_console.service import store_claims

__all__ = ["fake"]


def issue(fake: FakeGitHub, *labels: str, pull: bool = False) -> None:
    row: Obj = {
        "number": 7,
        "state": "open",
        "labels": [{"name": name} for name in labels],
    }
    if pull:
        row["pull_request"] = {}
    fake.routes["issues/7$"] = row


def test_plan_preserves_priority_and_product_labels(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(store_claims, "active_leases", lambda repo: ({}, ""))
    issue(
        fake,
        "factory",
        "factory:unowned",
        "factory:blocked",
        "ralph-task",
        "ralph-status:blocked",
        "ralph-priority:high",
        "bug",
        "via:local/model",
    )
    code, out = invoke(["park-plan", "issue:7", "--reason", "design approval", "--json"])
    assert code == 0, out
    report = json.loads(out)
    assert report["proposed_labels"] == [
        "bug",
        "factory:parked",
        "ralph-priority:high",
        "ralph-task",
    ]
    assert report["can_apply"] is False

    issue(fake, "bug", "factory:parked", "ralph-priority:high", "ralph-task")
    code, out = invoke(["park-plan", "issue:7", "--unpark", "--json"])
    assert code == 0, out
    assert json.loads(out)["proposed_labels"] == [
        "bug",
        "factory",
        "factory:unowned",
        "ralph-priority:high",
        "ralph-status:pending",
        "ralph-task",
    ]
    assert all("--method" not in call for call in fake.calls)


@pytest.mark.parametrize(
    "label", ["factory:claimed", "factory:local", "factory:12", "agent:astra-test"]
)
def test_conflicting_owner_refuses_even_with_clear_store(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch, label: str
) -> None:
    monkeypatch.setattr(store_claims, "active_leases", lambda repo: ({}, ""))
    issue(fake, "factory", "factory:unowned", label)
    code, out = invoke(["park-plan", "issue:7", "--reason", "pause", "--json"])
    assert code != 0
    report = json.loads(out)
    assert report["proposed_labels"] is None
    assert label in report["blockers"][0]


@pytest.mark.parametrize(
    "rows,problem", [({7: {"worker": "12", "active": False}}, ""), ({}, "unavailable")]
)
def test_unreconciled_or_unreadable_store_refuses(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch, rows: store_claims.Leases, problem: str
) -> None:
    monkeypatch.setattr(store_claims, "active_leases", lambda repo: (rows, problem))
    issue(fake, "factory:parked")
    code, out = invoke(["park-plan", "issue:7", "--unpark", "--json"])
    assert code != 0
    assert json.loads(out)["proposed_labels"] is None


def test_pr_and_unrelated_issue_are_not_unparkable(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(store_claims, "active_leases", lambda repo: ({}, ""))
    issue(fake, "factory:parked", pull=True)
    code, out = invoke(["park-plan", "issue:7", "--unpark", "--json"])
    assert code != 0
    assert json.loads(out)["proposed_labels"] is None
    issue(fake, "bug")
    code, out = invoke(["park-plan", "issue:7", "--unpark", "--json"])
    assert code != 0
    assert json.loads(out)["proposed_labels"] is None
