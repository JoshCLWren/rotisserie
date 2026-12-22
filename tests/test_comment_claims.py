"""Claiming and releasing with a comment (issue #743)."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest
from test_label_claims import (  # type: ignore[import-not-found]
    REPO,
    FakeGitHub,
    Neon,
    neon,
    offer,
    snapshot,
)

from rotisserie.factory_console.service import commentclaims, frontier, labelclaims, queue_gates

__all__ = ["neon"]  # shared fixture: the claim store


class CommentGitHub(FakeGitHub):  # type: ignore[misc]
    permission = "write"

    def repo_api(self, route: str) -> Any:
        if route.startswith("collaborators/"):
            return {"permission": self.permission}
        return super().repo_api(route)


def say(github: Any, body: str, actor: str = "sam") -> dict[str, object]:
    payload = {
        "action": "created",
        "sender": {"login": actor, "type": "User"},
        "issue": {"number": 7},
        "comment": {"body": body},
    }
    environment = {"GITHUB_ACTOR": actor, "GITHUB_REPOSITORY": REPO}
    return labelclaims.handle(github, "issue_comment", payload, environment)


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("/claim dot-abcd", ("claim", "dot-abcd")),
        ("/claim agent:Dot-ABCD\nI will start now.", ("claim", "dot-abcd")),
        ("/finish dot-abcd", ("release", "dot-abcd")),
        ("/claim", ("claim", "")),
        ("> /claim dot-abcd", None),
        ("```\n/claim dot-abcd\n```", None),
        ("Use /claim dot-abcd", None),
        ("/claim dot-abcd please", ("claim", "")),
        ("/help", ("help", "")),
        ("/etc/hosts is wrong", None),
        ("/claimed dot-abcd", None),
        ("", None),
    ],
)
def test_only_a_command_on_its_own_first_line_counts(body: str, expected: object) -> None:
    assert commentclaims.parse(body) == expected


def test_a_comment_claims_and_releases(neon: Neon, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(labelclaims, "_evidence", lambda github, claim: "")
    github = CommentGitHub({7: {"factory:available"}})
    assert say(github, "/claim dot-abcd")["status"] == "reserved"
    assert "agent:dot-abcd" in github.items[7]
    assert say(github, "/release dot-abcd")["status"] == "released"
    assert "agent:dot-abcd" not in github.items[7]


def test_a_second_agent_on_the_same_login_is_refused(neon: Neon) -> None:
    github = CommentGitHub({7: {"factory:available"}})
    say(github, "/claim dot-abcd")
    assert say(github, "/claim buffy-wxyz")["status"] != "reserved"
    assert "agent:dot-abcd" in github.items[7]
    assert "agent:buffy-wxyz" not in github.items[7]


def test_someone_else_cannot_release_a_claim(neon: Neon) -> None:
    github = CommentGitHub({7: {"factory:available"}})
    say(github, "/claim dot-abcd")
    assert say(github, "/release dot-abcd", actor="kim")["status"] == "restored"
    assert "agent:dot-abcd" in github.items[7]


@pytest.mark.parametrize("command", ["/claim dot-abcd", "/release dot-abcd", "/claim", "/help"])
def test_a_stranger_changes_nothing(neon: Neon, command: str) -> None:
    github = CommentGitHub({7: {"factory:available", "agent:dot-abcd"}})
    github.permission = "read"
    before = set(github.items[7])
    assert say(github, command)["reason"] == "no write access"
    assert github.items[7] == before
    assert not github.writes and not github.comments


def test_a_missing_name_is_explained(neon: Neon) -> None:
    github = CommentGitHub({7: {"factory:available"}})
    assert say(github, "/claim")["reason"] == "agent name"
    assert github.items[7] == {"factory:available"}
    assert github.comments[7]


def test_help_lists_every_command_beside_the_claim_status(neon: Neon) -> None:
    github = CommentGitHub({7: {"factory:available"}})
    say(github, "/claim dot-abcd")
    assert say(github, "/help")["status"] == "answered"
    status, answer = (row["body"] for row in github.comments[7])
    assert "Accepted" in status
    assert all(f"`/{name}`" in answer for name in commentclaims.COMMANDS)


@pytest.mark.parametrize(("store", "expected"), [(True, "/claim NAME"), (False, "database")])
def test_status_and_next_answer_from_the_claimable_work(
    neon: Neon, monkeypatch: pytest.MonkeyPatch, store: bool, expected: str
) -> None:
    work = snapshot(replace(offer("issue:7", "implement"), ready=True), authoritative=store)
    monkeypatch.setattr(frontier, "capture", lambda github, *, now: work)
    github = CommentGitHub({7: {"factory:available"}, 8: set()})
    say(github, "/status")
    say(github, "/next")
    free, following = (row["body"] for row in github.comments[7])
    assert expected in free and expected in following
    assert ("#7: implement" in following) is store


@pytest.mark.parametrize("typo", ["/release dot-abcq", "/release", "/claim"])
def test_a_typo_never_overwrites_the_accepted_answer(neon: Neon, typo: str) -> None:
    github = CommentGitHub({7: {"factory:available"}})
    say(github, "/claim dot-abcd")
    say(github, typo)
    assert "Accepted" in github.comments[7][0]["body"]
    assert len(github.comments[7]) == 2


def test_repeating_a_claim_restores_the_accepted_answer(neon: Neon) -> None:
    github = CommentGitHub({7: {"factory:available"}})
    say(github, "/claim dot-abcd")
    github.comments[7][0]["body"] = github.comments[7][0]["body"].split("\n")[0] + "\nother"
    assert say(github, "/claim dot-abcd")["status"] == "already-held"
    assert "Accepted" in github.comments[7][0]["body"]


def test_release_keeps_the_label_when_the_store_is_unreadable(
    neon: Neon, monkeypatch: pytest.MonkeyPatch
) -> None:
    github = CommentGitHub({7: {"factory:available"}})
    say(github, "/claim dot-abcd")

    def unreadable(github: object, number: int) -> None:
        raise RuntimeError("down")

    monkeypatch.setattr(labelclaims, "_holder", unreadable)
    assert say(github, "/release dot-abcd")["store"] == "unknown"
    assert "agent:dot-abcd" in github.items[7]


def test_work_held_only_by_the_limit_is_free_to_claim(
    neon: Neon, monkeypatch: pytest.MonkeyPatch
) -> None:
    full = f"{queue_gates.IMPLEMENT_FULL} (6 of 6)."
    held = replace(offer("issue:7", "implement", status="held"), hold_reasons=(full,))
    monkeypatch.setattr(frontier, "capture", lambda github, *, now: snapshot(held))
    github = CommentGitHub({7: {"factory:available"}})
    say(github, "/status")
    say(github, "/next")
    assert "is free" in github.comments[7][0]["body"]
    assert "#7: implement" in github.comments[7][1]["body"]


def test_repeating_a_claim_renews_it(neon: Neon, monkeypatch: pytest.MonkeyPatch) -> None:
    github = CommentGitHub({7: {"factory:available"}})
    say(github, "/claim dot-abcd")
    monkeypatch.setattr(
        labelclaims, "renew", lambda *_: {"status": "renewed", "expires_at": "a later time"}
    )
    answer = say(github, "/claim dot-abcd")
    assert (answer["status"], answer["expires_at"]) == ("already-held", "a later time")
    assert "expires a later time" in github.comments[7][0]["body"]


def test_a_claim_that_cannot_be_renewed_is_never_called_accepted(
    neon: Neon, monkeypatch: pytest.MonkeyPatch
) -> None:
    github = CommentGitHub({7: {"factory:available"}})
    say(github, "/claim dot-abcd")
    refused = {"status": "held", "reason": "the lease expired"}
    monkeypatch.setattr(labelclaims, "renew", lambda *_: refused)
    say(github, "/claim dot-abcd")
    body = github.comments[7][0]["body"]
    assert "Accepted" not in body
    assert "the lease expired" in body and "/release dot-abcd" in body
