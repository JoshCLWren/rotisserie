"""An ``agent:NAME`` label shows a store claim, and the two never stay apart."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from typing import Any, cast

import pytest
from test_expired_claim_release import Store, store  # type: ignore[import-not-found]  # noqa: F401
from test_label_claims import (  # type: ignore[import-not-found]
    ACTIONS_ENV,
    NOW,
    REPO,
    FakeGitHub,
    Neon,
    event,
    neon,  # noqa: F401
    snapshot,
)

from rotisserie.factory_console.github import GitHub
from rotisserie.factory_console.service import board, external, labelclaims, labels

AGENT = "agent:chatgpt"
CLIENT = "external:alice/agent.chatgpt"


def send(github: FakeGitHub, label: str, action: str, actor: str = "alice") -> dict[str, object]:
    return labelclaims.handle(
        cast(GitHub, github),
        "issues",
        event(label, action, sender=actor),
        {**ACTIONS_ENV, "GITHUB_ACTOR": actor, "GITHUB_TRIGGERING_ACTOR": actor},
    )


def item(*names: str) -> FakeGitHub:
    return FakeGitHub({7: {"factory", "factory:unowned", *names}})


# Events -----------------------------------------------------------------------------


def test_adding_an_agent_label_records_a_claim_under_its_own_client(neon: Neon) -> None:  # noqa: F811
    github = item(AGENT)
    assert send(github, AGENT, "labeled")["status"] == "reserved"
    assert neon.claims[7]["client"] == "agent.chatgpt"
    assert AGENT in github.items[7] and "factory:claimed" not in github.items[7]
    assert AGENT in github.comments[7][0]["body"]


def test_agents_sharing_one_login_race_and_exactly_one_keeps_its_label(neon: Neon) -> None:  # noqa: F811
    github = item(AGENT, "agent:codex")
    gate = threading.Barrier(2)

    def claim(label: str) -> object:
        gate.wait()
        return send(github, label, "labeled")["status"]

    with ThreadPoolExecutor(2) as pool:
        answers = sorted(map(str, pool.map(claim, (AGENT, "agent:codex"))))
    assert answers == ["conflict", "reserved"]
    winner = str(neon.claims[7]["client"]).replace("agent.", "agent:")
    assert {n for n in github.items[7] if n.startswith("agent:")} == {winner}


def test_removing_the_label_ends_the_claim(neon: Neon, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    monkeypatch.setattr(labelclaims, "_evidence", lambda github, claim: "")
    github = item(AGENT)
    send(github, AGENT, "labeled")
    github.items[7].discard(AGENT)
    assert send(github, AGENT, "unlabeled")["status"] == "released"
    assert neon.claims == {}


def test_refused_evidence_still_ends_an_agent_claim(
    neon: Neon,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def action(github: Any, *, operation: str, **kwargs: Any) -> dict[str, object]:
        if operation == "handoff":
            raise ValueError("no decisive review")
        return dict(neon.action(github, operation=operation, **kwargs))

    monkeypatch.setattr(external, "claim_action", action)
    monkeypatch.setattr(
        labelclaims, "_evidence", lambda github, claim: f"https://github.com/{REPO}/pull/12"
    )
    github = item(AGENT)
    send(github, AGENT, "labeled")
    github.items[7].discard(AGENT)
    assert send(github, AGENT, "unlabeled")["operation"] == "release"
    assert neon.claims == {} and AGENT not in github.items[7]
    assert "no decisive review" in github.comments[7][0]["body"]


def test_another_login_cannot_end_the_claim(neon: Neon) -> None:  # noqa: F811
    github = item(AGENT)
    send(github, AGENT, "labeled")
    github.items[7].discard(AGENT)
    assert send(github, AGENT, "unlabeled", actor="mallory")["status"] == "restored"
    assert AGENT in github.items[7] and 7 in neon.claims


def test_an_agent_cannot_join_or_end_a_plain_claim_on_its_login(neon: Neon) -> None:  # noqa: F811
    github = item("factory:claimed")
    send(github, "factory:claimed", "labeled")
    github.items[7].add(AGENT)
    assert send(github, AGENT, "labeled")["status"] == "conflict"
    assert AGENT not in github.items[7] and "Held by @alice" in github.comments[7][0]["body"]
    assert send(github, AGENT, "unlabeled")["status"] == "no-label-claim"
    assert neon.claims[7]["client"] == "label" and "factory:claimed" in github.items[7]


def test_a_losing_agent_cannot_end_the_winners_claim(neon: Neon) -> None:  # noqa: F811
    github = item(AGENT)
    send(github, AGENT, "labeled")
    github.items[7].add("agent:codex")
    assert send(github, "agent:codex", "labeled")["status"] == "conflict"
    assert send(github, "agent:codex", "unlabeled")["status"] == "no-label-claim"
    assert neon.claims[7]["client"] == "agent.chatgpt"
    assert AGENT in github.items[7] and "factory:claim-rejected" not in github.items[7]


def test_a_label_removed_and_added_again_keeps_its_claim(neon: Neon) -> None:  # noqa: F811
    github = item(AGENT)
    send(github, AGENT, "labeled")
    # Both events run only after the agent has put the label back.
    assert send(github, AGENT, "unlabeled")["status"] == "kept"
    assert send(github, AGENT, "labeled")["status"] == "already-held"
    assert 7 in neon.claims and AGENT in github.items[7]


def test_a_late_run_claims_nothing_when_the_label_is_gone(neon: Neon) -> None:  # noqa: F811
    github = item()
    assert send(github, AGENT, "labeled")["reason"] == "withdrawn"
    assert neon.claims == {}


def test_an_agent_that_holds_the_issue_needs_no_claim_on_its_pull_request(
    neon: Neon,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    github = item(AGENT)
    send(github, AGENT, "labeled")
    github.items[12] = {"factory", AGENT}
    monkeypatch.setattr(labelclaims, "_linked_claim", lambda github, number, actor: neon.claims[7])
    payload = event(AGENT, "labeled")
    payload["issue"] = {**payload["issue"], "number": 12, "pull_request": {}}
    answer = labelclaims.handle(cast(GitHub, github), "issues", payload, ACTIONS_ENV)
    assert answer["status"] == "already-held" and set(neon.claims) == {7}
    assert AGENT not in github.items[12] and AGENT in github.items[7]
    assert "already holds issue:7" in github.comments[12][0]["body"]


def test_the_linked_claim_belongs_to_the_pull_requests_author(neon: Neon) -> None:  # noqa: F811
    github = item(AGENT)
    send(github, AGENT, "labeled")

    class Pulls:
        repo = REPO

        def repo_api(self, path: str) -> dict[str, Any]:
            return {"number": 12, "user": {"login": "alice"}, "body": "Closes #7", "title": "x"}

    pulls = cast(GitHub, Pulls())
    assert labelclaims._linked_claim(pulls, 12, "alice") == neon.claims[7]
    assert labelclaims._linked_claim(pulls, 12, "mallory") is None


def test_an_unusable_name_is_refused_with_a_reason(neon: Neon) -> None:  # noqa: F811
    github = item("agent:two words")
    assert send(github, "agent:two words", "labeled")["status"] == "ignored"
    assert "agent:two words" not in github.items[7] and neon.claims == {}
    assert "not a usable agent name" in github.comments[7][0]["body"]


def test_a_comment_renews_an_agent_claim(neon: Neon) -> None:  # noqa: F811
    github = item(AGENT)
    send(github, AGENT, "labeled")
    payload = {**event("", "created"), "comment": {"body": "working"}}
    answer = labelclaims.handle(cast(GitHub, github), "issue_comment", payload, ACTIONS_ENV)
    assert answer["status"] == "renewed"


# Doctor -----------------------------------------------------------------------------


def repair(github: FakeGitHub, **over: Any) -> labels.Report:
    return labels.repair(cast(GitHub, github), now=NOW, snapshot=snapshot(), **over)


def aged(github: FakeGitHub, minutes: int) -> FakeGitHub:
    github.updated[7] = (NOW - timedelta(minutes=minutes)).isoformat().replace("+00:00", "Z")
    return github


def test_the_doctor_keeps_a_label_its_claim_backs(store: Store) -> None:  # noqa: F811
    store.hold(7, "claim-7", timedelta(hours=-1), operation=CLIENT)
    github = aged(item(AGENT), 60)
    report = repair(github)
    assert github.writes == [] and store.revoked == []
    assert {"target": "issue:7", "holds": [f"outside agent hold {AGENT}"]} in report.holds


def test_the_doctor_drops_a_label_with_no_claim_and_says_why(store: Store) -> None:  # noqa: F811
    github = aged(item(AGENT), 11)
    report = repair(github)
    assert AGENT not in github.items[7]
    assert report.released_agents == [{"number": 7, "agents": [AGENT], "status": "released"}]
    assert len(github.comments[7]) == 1 and AGENT in github.comments[7][0]["body"]
    assert repair(github).applied == []


def test_the_doctor_leaves_a_new_request_alone(store: Store) -> None:  # noqa: F811
    github = aged(item(AGENT), 5)
    repair(github)
    assert AGENT in github.items[7]


def test_the_doctor_ends_a_claim_whose_label_is_gone(store: Store) -> None:  # noqa: F811
    store.hold(7, "claim-7", timedelta(hours=-1), operation=CLIENT)
    report = repair(aged(item(), 60))
    assert store.revoked == ["claim-7"]
    assert report.released_claims[0]["status"] == "released"


def test_a_label_on_the_pr_keeps_the_claim_on_its_issue(store: Store) -> None:  # noqa: F811
    for number in (7, 8):
        store.hold(number, "claim-7", timedelta(hours=-1), operation=CLIENT)
    github = aged(item(), 60)
    github.items[8] = {"factory", AGENT}
    repair(github)
    assert store.revoked == []


def test_a_label_added_after_the_listing_keeps_its_claim(
    store: Store,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store.hold(7, "claim-7", timedelta(hours=-1), operation=CLIENT)
    github = aged(item(), 60)
    stale = [github._row(7)]
    github.items[7].add(AGENT)
    monkeypatch.setattr(labels, "open_items", lambda _: stale)
    repair(github)
    assert store.revoked == []


def test_a_day_expired_agent_claim_and_its_label_go_in_one_pass(store: Store) -> None:  # noqa: F811
    store.hold(7, "claim-7", timedelta(hours=25), operation=CLIENT)
    github = aged(item(AGENT), 60)
    repair(github)
    assert store.revoked == ["claim-7"] and AGENT not in github.items[7]


def test_an_unreadable_store_changes_no_agent_label(store: Store) -> None:  # noqa: F811
    store.problem = "store is down"
    github = aged(item(AGENT), 60)
    repair(github)
    assert AGENT in github.items[7] and store.revoked == []


@pytest.mark.parametrize("names", [{AGENT}, {AGENT, "factory:claimed"}])
def test_the_board_flags_an_agent_label_with_no_claim(names: set[str]) -> None:
    assert board.ownership(names, None)[1] == ["an agent label with no claim in the store"]
    assert board.ownership(names, {"operation": CLIENT})[1] == []
    other = {"operation": "external:alice/label"}
    assert board.ownership(names, other)[1] == ["an agent label with no claim in the store"]
