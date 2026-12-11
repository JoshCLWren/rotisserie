"""A repeated split reuses the open children of the parent instead of filing copies."""

from __future__ import annotations

from typing import Any

import factory_self_heal as heal
import factory_self_heal_split as split
import factory_split_plan as plans
import pytest
from tests.test_factory_self_heal_split import Hub, env, record_plan  # noqa: F401
from tests.test_factory_item_loop import heal_budget
from tests.test_factory_split_plan import PARENT


class Existing(Hub):
    """A hub whose open issue listing already holds earlier children."""

    def __init__(self, repo: str, rows: list[dict[str, Any]]) -> None:
        super().__init__(repo)
        self.rows = rows

    def api(self, path: str, *args: str, payload: object | None = None) -> Any:
        if path.startswith("issues?state=open&labels=factory"):
            return self.rows if "page=1" in path else []
        return super().api(path, *args, payload=payload)


def sweep(repo: str, hub: Hub) -> list[dict[str, Any]]:
    return split.advance_splits(hub, heal.LedgerStore(repo), [], heal_budget())


def test_unrelated_same_title_issues_are_not_adopted(env) -> None:  # noqa: F811
    _, repo = env
    plan = record_plan(repo)
    old = [
        {"number": 6087 + i, "title": child["title"], "body": f"# {child['title']}\n\nold"}
        for i, child in enumerate(plan["children"])
    ]
    old.append({"number": 5, "title": "Reader", "body": "x", "pull_request": {}})
    hub = Existing(repo, old)
    found = sweep(repo, hub)
    assert len(hub.created) == 3
    assert found[0]["status"] == "split done"
    assert found[0]["children"] == [5001, 5002, 5003]


def test_a_child_carrying_the_marker_is_reused_whatever_its_title(env) -> None:  # noqa: F811
    _, repo = env
    plan = record_plan(repo)
    first = plan["children"][0]["title"]
    marked = {
        "number": 6200,
        "title": "Renamed by a human",
        "user": {"login": "github-actions[bot]"},
        "body": plans.child_marker(PARENT, 1) + "\n\nbody",
    }
    hub = Existing(repo, [marked])
    sweep(repo, hub)
    assert first not in [row["title"] for row in hub.created]
    assert len(hub.created) == 2


def test_only_missing_children_are_created_and_the_parent_is_never_its_own_child(env) -> None:  # noqa: F811
    _, repo = env
    record_plan(repo)
    rows = [
        {"number": PARENT, "title": "Reader", "body": "the parent itself"},
        {"number": 6300, "title": "Schema", "body": plans.child_marker(PARENT, 1),
         "user": {"login": "ordinary-user"}},
    ]
    hub = Existing(repo, rows)
    sweep(repo, hub)
    assert [row["title"] for row in hub.created] == ["Reader", "Schema", "Writer"]


def test_trusted_untyped_history_resumes_without_inventing_a_type(env) -> None:  # noqa: F811
    from tests.test_factory_split_plan import raw

    _, repo = env
    historical = plans.validate(raw(), PARENT)
    for child in historical["children"]:
        del child["work_type"]
    with pytest.raises(plans.PlanError, match="work_type"):
        plans.validate(historical, PARENT)
    store = heal.LedgerStore(repo)
    store.record([plans.plan_event(historical, "1")])
    store.record([split.event("child", PARENT, "2", index=2, child=4899)])
    hub = Existing(repo, [])
    assert sweep(repo, hub)[0]["children"] == [4899, 5001, 5002]
    assert all("Work type:" not in row["body"] for row in hub.created)
    assert "#4899" in hub.created[0]["body"]
    assert all(row["title"] != "Reader" for row in hub.created)
    assert "invalid stored split plan" not in str(sweep(repo, hub))
    assert len(hub.created) == 2
