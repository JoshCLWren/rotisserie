"""One claim can cover an issue and its pull request; every answer names the real one."""

from __future__ import annotations

import argparse
from typing import Any, cast

import pytest
from test_factory_assign import (  # type: ignore[import-not-found]
    FakeGitHub as AssignGitHub,
)
from test_factory_assign import arguments, context, not_paused
from test_factory_board import (  # type: ignore[import-not-found]
    build,
    labelled,
    offer,
    pull,
    snapshot,
)
from test_label_claims import (  # type: ignore[import-not-found]
    ACTIONS_ENV,
    FakeGitHub,
    Neon,
    event,
    neon,
)

from rotisserie.factory_console.commands.assign import cmd_assign
from rotisserie.factory_console.commands.claims import cmd_finish
from rotisserie.factory_console.github import GitHub
from rotisserie.factory_console.service import assign, board, claimops, labelclaims

__all__ = ["neon", "not_paused"]  # shared fixtures: the claim store, and no factory pause
AGENT = "agent:chatgpt"


class PullGitHub(FakeGitHub):  # type: ignore[misc]
    """Pull request 12 closes issue 7."""

    def repo_api(self, route: str, **_: object) -> Any:
        if route.startswith("pulls/"):
            head = {"ref": "x", "sha": "a" * 40}
            user = {"login": "alice"}
            return {"number": 12, "user": user, "body": "Closes #7", "title": "x", "head": head}
        return super().repo_api(route)


def _added(github: PullGitHub) -> dict[str, Any]:
    payload = event(AGENT, "labeled")
    payload["issue"] = {**payload["issue"], "number": 12, "pull_request": {}}
    return labelclaims.handle(cast(GitHub, github), "issues", payload, ACTIONS_ENV)


@pytest.mark.parametrize(("targets", "kept"), [([7, 12], True), ([7], False)])
def test_a_repeated_label_never_hides_the_claim_that_covers_the_pull_request(
    neon: Neon, targets: list[int], kept: bool
) -> None:
    claim = {
        "claim_id": "c1", "actor": "alice", "client": "agent.chatgpt",
        "target": f"{'pr:12' if kept else 'issue:7'}", "targets": targets,
        "action": "review-findings" if kept else "implement", "head": "a" * 40,
    }  # fmt: skip
    neon.claims = dict.fromkeys(targets, claim)
    github = PullGitHub({7: {"factory", AGENT}, 12: {"factory", AGENT}})
    assert _added(github)["status"] == "already-held"
    assert (AGENT in github.items[12]) is kept
    assert AGENT in github.items[7]


def _assign(
    monkeypatch: pytest.MonkeyPatch, github: AssignGitHub, answer: dict[str, object]
) -> dict[str, object]:
    monkeypatch.setattr(claimops, "claim", lambda *_, **__: answer)
    return assign.assign(cast(GitHub, github), context(github)[0].clock, "pr:7", "claude")


def test_assigning_a_pull_request_of_a_held_issue_names_the_issue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    github = AssignGitHub(labels=set(), known={"agent:claude"})
    data = _assign(monkeypatch, github, {"status": "already-held", "target": "issue:5"})
    assert data["status"] == "refused"
    assert "issue:5" in str(data["reason"])
    assert github.comments == []


def test_a_rejected_receipt_is_never_reported_as_assigned(monkeypatch: pytest.MonkeyPatch) -> None:
    github = AssignGitHub(labels=set(), known={"agent:claude"})
    data = _assign(monkeypatch, github, {"status": "reserved", "target": "pr:7"})
    assert data["status"] == "refused"
    assert "agent:claude" in str(data["reason"])
    assert github.comments == []


def test_the_claim_answer_keeps_the_target_the_controller_named() -> None:
    answer: dict[str, object] = {"result": {"status": "already-held", "target": "issue:5"}}
    assert claimops._summarize(answer)["target"] == "issue:5"


@pytest.mark.parametrize(
    ("answer", "moves_on"),
    [
        ({"status": "released"}, True),
        ({"status": "no-label-claim"}, True),
        ({"status": "held", "reason": "store unknown"}, False),
        ({"status": "restored"}, False),
        ({"status": "refused", "reason": "checks failing"}, False),
        ({"result": {"result": "unknown", "reason": "no answer"}}, False),
    ],
)
def test_an_agent_is_replaced_only_when_its_claim_has_ended(
    monkeypatch: pytest.MonkeyPatch, answer: dict[str, object], moves_on: bool
) -> None:
    github = AssignGitHub(labels={"agent:freebuff"}, known={"agent:claude"})
    claims: list[str] = []

    def finish(*_: object, label: str, **__: object) -> dict[str, object]:
        github.labels.discard(label)
        return answer

    def claim(*_: object, label: str, **__: object) -> dict[str, object]:
        claims.append(label)
        return {"status": "conflict"}

    monkeypatch.setattr(claimops, "finish", finish)
    monkeypatch.setattr(claimops, "claim", claim)
    clock = context(github)[0].clock
    data = assign.assign(cast(GitHub, github), clock, "pr:7", "claude")
    assert data["status"] == "refused"
    assert claims == (["agent:claude"] if moves_on else [])
    assert ("agent:freebuff" in github.labels) is not moves_on


def test_finish_puts_the_label_back_when_the_claim_state_is_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    github = AssignGitHub(labels={"agent:claude"})

    def finish(*_: object, label: str, **__: object) -> dict[str, object]:
        github.labels.discard(label)
        return {"status": "held", "store": "unknown"}

    monkeypatch.setattr(claimops, "finish", finish)
    ctx, _ = context(github)
    cmd_finish(ctx, argparse.Namespace(what="pr:7", no_wait=False, timeout=1))
    assert github.labels == {"agent:claude"}


def test_an_unread_store_is_not_an_ownership_conflict() -> None:
    for labels in ({AGENT}, {"factory:claimed"}):
        assert board.ownership(labels, None)[1]
        assert board.ownership(labels, None, store_ok=False)[1] == []


def test_no_wait_never_replaces_another_agent() -> None:
    github = AssignGitHub(labels={"agent:freebuff"}, known={"agent:claude"})
    clock = context(github)[0].clock
    data = assign.assign(cast(GitHub, github), clock, "pr:7", "claude", wait=False)
    assert data["status"] == "refused"
    assert "agent:freebuff" in str(data["reason"])
    assert github.labels == {"agent:freebuff"}
    assert github.comments == []


@pytest.mark.parametrize("wait", [False, True])
def test_only_a_granted_claim_is_called_assigned(
    monkeypatch: pytest.MonkeyPatch, wait: bool
) -> None:
    monkeypatch.setattr(claimops, "_wait_answer", lambda *_: {"result": {"status": "reserved"}})
    github = AssignGitHub(labels=set(), known={"agent:claude"})
    ctx, stream = context(github)
    outcome = cmd_assign(ctx, arguments(no_wait=not wait))
    body = github.comments[0]["body"]
    assert outcome.data["status"] == ("assigned" if wait else "requested")
    assert ("**Assigned to `agent:claude`.**" in body) is wait
    assert ("not yours until the factory accepts it" in body) is not wait
    assert ("agent waits for it" in stream.getvalue()) is not wait
    assert ("accept" in outcome.data) is wait
    # The agent's own accepted claim is the go signal, not a reason to stop.
    assert "says `Accepted` for `agent:claude`" in body
    assert "Your own claim then shows as `LEASE_VERDICT=held-by-<holder>`" in body


def test_an_unanswered_claim_says_how_to_end_it(monkeypatch: pytest.MonkeyPatch) -> None:
    unanswered = {"result": {"result": "unknown", "reason": "no answer"}}
    monkeypatch.setattr(claimops, "_wait_answer", lambda *_: unanswered)
    github = AssignGitHub(labels=set(), known={"agent:claude"})
    clock = context(github)[0].clock
    data = assign.assign(cast(GitHub, github), clock, "pr:7", "claude")
    assert data["status"] == "refused"
    assert "baste finish pr:7" in str(data["reason"])
    assert github.comments == []


def test_finish_keeps_a_label_the_controller_restored(monkeypatch: pytest.MonkeyPatch) -> None:
    github = AssignGitHub(labels={"agent:claude"})
    monkeypatch.setattr(claimops, "finish", lambda *_, **__: {"status": "restored"})
    cmd_finish(context(github)[0], argparse.Namespace(what="pr:7", no_wait=False, timeout=1))
    assert github.labels == {"agent:claude"}


@pytest.mark.parametrize("store", [True, False])
def test_the_board_reports_unbacked_labels_only_when_it_read_the_store(store: bool) -> None:
    offers = snapshot(offer("pr:9", "review"), store=store)
    linked = pull(9, AGENT, body="Closes #5")
    issues = [labelled(5, "factory", AGENT), labelled(6, "factory", AGENT)]
    data = build(offers, pulls=[linked], issues=issues)
    found = {row["target"]: row["conflicts"] for row in data["ownership_conflicts"]}
    assert bool(found) is store
    if store:
        assert any("issue #5" in text for text in found["pr:9"])
        assert "issue:6" in found
