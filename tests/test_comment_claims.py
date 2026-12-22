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

from rotisserie.factory_console.service import commentclaims, frontier, labelclaims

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
