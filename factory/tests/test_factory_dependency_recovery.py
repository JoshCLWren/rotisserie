"""Closure and catch-up wake paths use durable links and fenced target writes."""

from contextlib import nullcontext
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import unquote

import factory_dependency_recovery as recovery
import pytest

from tests import turso_support as support

NOW = datetime(2026, 12, 18, tzinfo=UTC)
OLD = "2025-01-01T00:00:00Z"


class Hub:
    repo = "test/factory"

    def __init__(self):
        self.row = {"number": 4321, "state": "open", "body": "",
                    "updated_at": OLD, "labels": [{"name": n} for n in
                    ("factory", "factory:unowned", "factory:blocked", "factory:building",
                     "factory:claimed", "priority:high")]}
        self.blocker = "closed"
        self.native = []
        self.deleted = []
        self.routes = []
        self.notes = []

    def api(self, route, *args):
        self.routes.append(route)
        if route.startswith("issues?state=open"):
            assert args == ("--paginate", "--slurp")
            return [[], [deepcopy(self.row)]]
        if route == "issues/3":
            return {"number": 3, "state": self.blocker}
        if route.startswith("issues/3/dependencies/blocking?"):
            return [[]]
        if route == "issues/4321":
            return deepcopy(self.row)
        if route.startswith("issues/4321/dependencies/"):
            return [self.native]
        if route.startswith("issues/4321/labels/"):
            assert args == ("--method", "DELETE")
            name = unquote(route.rsplit("/", 1)[-1])
            self.deleted.append(name)
            self.row["labels"].remove({"name": name})
            return []
        raise AssertionError(route)

    def comments(self, number):
        assert number == 4321
        return self.notes


@pytest.fixture
def hub(monkeypatch):
    monkeypatch.setattr(recovery.ledger, "enabled", lambda: True)
    monkeypatch.setattr(recovery.fence, "reserve", lambda *_: nullcontext(lambda: True))
    monkeypatch.setattr(recovery.deps, "read_links", lambda _: [
        recovery.deps.Link(3, 4321, "blocks", "operator")
    ])
    return Hub()


@pytest.mark.parametrize("event", [3, None], ids=["direct-close", "historical-hourly-catchup"])
def test_closed_prerequisite_and_orphan_stages_recover_without_a_merge(hub, event):
    assert recovery.recover(hub, NOW, event) == [4321]
    assert hub.deleted == ["factory:blocked", "factory:building", "factory:claimed"]
    assert {label["name"] for label in hub.row["labels"]} == {"factory", "factory:unowned", "priority:high"}
    assert "issues/3" in hub.routes
    assert recovery.recover(hub, NOW, event) == []
    assert len(hub.deleted) == 3


def test_active_lease_wins_even_without_an_owner_label(hub, monkeypatch):
    monkeypatch.setattr(recovery.fence, "reserve", lambda *_: nullcontext(lambda: False))
    assert recovery.recover(hub, NOW, 3) == []
    assert hub.deleted == []


def test_reopen_and_unreadable_store_do_not_release(hub, monkeypatch):
    hub.blocker = "open"
    assert recovery.recover(hub, NOW, 3) == []
    monkeypatch.setattr(recovery.ledger, "enabled", lambda: False)
    assert recovery.recover(hub, NOW) == []
    assert hub.deleted == []


def test_another_open_native_dependency_survives(hub):
    hub.native = [{"number": 88, "state": "open"}]
    assert recovery.recover(hub, NOW, 3) == [4321]
    assert hub.deleted == ["factory:building", "factory:claimed"]


@pytest.mark.parametrize("extra", ["agent:outside", "needs-human", "factory:override"])
def test_safety_holds_and_fresh_requests_are_not_owned_by_recovery(hub, extra):
    hub.row["labels"].append({"name": extra})
    assert recovery.recover(hub, NOW) == []
    hub.row["labels"].pop()
    hub.row["updated_at"] = NOW.isoformat()
    assert recovery.recover(hub, NOW) == []
    assert not hub.deleted


def test_existing_hourly_caller_also_wakes_on_direct_closure():
    root = Path(__file__).resolve().parents[2]
    caller = (root / "factory/install/callers/rotisserie-label-claim.yml").read_text()
    reusable = (root / ".github/workflows/rotisserie-label-claim.yml").read_text()
    assert "issues:\n    types: [labeled, unlabeled, closed]" in caller
    assert "github.event_name == 'issues' && github.event.action == 'closed'" in reusable
    assert 'args+=(--closed "$CLOSED_ISSUE")' in reusable
    assert 'factory_dependency_recovery.py "${args[@]}"' in reusable


def test_operation_fence_excludes_a_live_worker_and_releases_only_itself(tmp_path, monkeypatch):
    with support.bound("file", tmp_path / "state.sqlite", monkeypatch) as (_, repo):
        worker = support.workers_by_source()["nvidia"][0]
        assert recovery.ledger.acquire_lease(repo, worker, [19])
        with recovery.fence.reserve(repo, 19) as owns:
            assert not owns()
        assert recovery.ledger.target_lease(repo, 19)["worker"] == worker
        with recovery.fence.reserve(repo, 20) as owns:
            assert owns()
            assert not recovery.ledger.acquire_operation_lease(repo, "competing-repair", 20)
        assert recovery.ledger.target_lease(repo, 20) is None
