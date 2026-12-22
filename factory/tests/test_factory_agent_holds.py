"""An `agent:NAME` label shows a store claim: selection skips it, the doctor checks it."""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / ".github" / "scripts"
sys.path.insert(0, str(SCRIPTS))

policy = importlib.import_module("factory_work_policy")
label_policy = importlib.import_module("factory_label_policy")
heal = importlib.import_module("factory_self_heal")


def item(number: int, labels: list[str], *, pr: bool = False) -> dict[str, object]:
    row: dict[str, object] = {
        "number": number,
        "state": "OPEN",
        "labels": [{"name": label} for label in labels],
        "body": "Do the thing.",
        "createdAt": "2026-11-20T00:00:00Z",
    }
    if pr:
        row |= {
            "isDraft": False,
            "headRefName": f"factory/18-{number + 1}-nvidia",
            "headRefOid": "a" * 40,
            "body": f"Closes #{number + 1}",
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN",
        }
    return row


def test_selection_skips_an_agent_held_issue_and_pr() -> None:
    free = item(10, ["factory", "factory:unowned"])
    held = item(11, ["factory", "factory:unowned", "agent:chatgpt"])
    assert policy.issue_is_static_candidate(free, set())
    assert not policy.issue_is_static_candidate(held, set())
    review = ["factory", "factory:unowned", "factory:review"]
    assert policy.pr_is_static_candidate(item(20, review, pr=True), {})
    assert not policy.pr_is_static_candidate(item(22, [*review, "agent:claude"], pr=True), {})
    assert policy.agent_hold({"factory", "agent:"}) is None


HELD = frozenset({"factory", "factory:review", "agent:x"})


def test_the_label_policy_keeps_an_agent_label_its_claim_backs() -> None:
    holder = label_policy.Holder("external", "alice", "agent.x", "c")
    plan = label_policy.plan(
        label_policy.Facts(7, "pr", HELD, holder, agent_ages={"agent:x": 9999})
    )
    assert not plan.changes
    assert plan.holds == ("outside agent hold agent:x",)


def test_a_rejection_label_expires_on_an_agent_held_item() -> None:
    holder = label_policy.Holder("external", "alice", "agent.x", "c")
    labels = HELD | {"factory:claim-rejected"}
    for age, removed in ((3599, ()), (3600, ("factory:claim-rejected",))):
        plan = label_policy.plan(label_policy.Facts(7, "pr", labels, holder, rejected_age=age))
        assert plan.remove == removed


@pytest.mark.parametrize(
    "holder",
    [
        label_policy.NO_HOLDER,
        label_policy.Holder("factory", "41"),
        label_policy.Holder("external", "alice", "agent.other", "c"),
        label_policy.Holder("external", "alice", "label", "c"),
    ],
    ids=["nobody", "a-worker", "another-agent", "a-plain-claim-on-one-login"],
)
def test_the_label_policy_drops_an_agent_label_no_claim_backs(holder: object) -> None:
    plan = label_policy.plan(
        label_policy.Facts(7, "pr", HELD, holder, agent_ages={"agent:x": 600})
    )
    assert "agent:x" in plan.remove


@pytest.mark.parametrize(
    ("holder", "age"),
    [
        (label_policy.NO_HOLDER, 599),
        (label_policy.NO_HOLDER, None),
        (label_policy.UNKNOWN_HOLDER, 9999),
    ],
    ids=["young-request", "unknown-age", "store-down"],
)
def test_the_label_policy_waits_when_a_claim_may_still_be_coming(
    holder: object, age: int | None
) -> None:
    plan = label_policy.plan(
        label_policy.Facts(7, "pr", HELD, holder, agent_ages={"agent:x": age})
    )
    assert not plan.changes and plan.holds


def test_a_manual_only_item_loses_only_the_dead_agent_label() -> None:
    plan = label_policy.plan(
        label_policy.Facts(
            7,
            "issue",
            HELD | {"factory:merge-conflict"},
            label_policy.NO_HOLDER,
            agent_ages={"agent:x": 9999},
            manual_only=True,
        )
    )
    assert plan.remove == ("agent:x",) and plan.add == ()


def test_each_agent_label_has_its_own_client() -> None:
    assert label_policy.claim_client("agent:astra-lzks") == "agent.astra-lzks"
    assert label_policy.claim_label("agent.astra-lzks") == "agent:astra-lzks"
    assert label_policy.claim_client("factory:claimed") == "label"
    for bad in ("agent:", "agent:two words", "agent:" + "x" * 60, "bug"):
        assert label_policy.claim_client(bad) is None


def test_an_unheld_claim_label_is_dropped() -> None:
    unheld = label_policy.plan(
        label_policy.Facts(
            7,
            "pr",
            frozenset({"factory", "factory:review", "factory:claimed"}),
            label_policy.NO_HOLDER,
            claimed_age=3 * 3600,
        )
    )
    assert "factory:claimed" in unheld.remove


def test_self_heal_treats_an_agent_label_as_a_holder() -> None:
    assert heal.label_holder({"factory:changes-requested", "agent:codex"}) == (
        "outside agent label agent:codex"
    )
