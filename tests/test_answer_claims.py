"""``baste answer``: claim commands answered without an Actions runner."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from test_comment_claims import CommentGitHub  # type: ignore[import-not-found]
from test_label_claims import REPO, Neon, neon  # type: ignore[import-not-found]

from rotisserie.factory_console.service import answer, labelclaims
from rotisserie.factory_console.service.claim_status import STATUS_MARKER, status_comment

__all__ = ["neon"]

NOW = datetime(2026, 12, 22, 6, 0, tzinfo=UTC)
MADE = "2026-12-22T05:50:00Z"


def comment(number: int, body: str, login: str = "sam", **extra: object) -> dict[str, Any]:
    return {
        "id": number,
        "body": body,
        "user": {"login": login, "type": "User"},
        "created_at": MADE,
        "updated_at": MADE,
        "issue_url": f"https://api.github.com/repos/{REPO}/issues/7",
        "html_url": f"https://github.com/{REPO}/issues/7#issuecomment-{number}",
        "reactions": {"eyes": 0},
        **extra,
    }


class LocalGitHub(CommentGitHub):  # type: ignore[misc]
    """Serves the repository's recent comments and records the eyes marks."""

    def __init__(self, *rows: dict[str, Any]) -> None:
        super().__init__({7: {"factory:available"}})
        self.rows = {row["id"]: row for row in rows}
        self.removed: list[int] = []

    def whoami(self) -> str:
        return "sam"

    def repo_api(self, route: str) -> Any:
        if route.startswith("issues/comments?"):
            return list(reversed(self.rows.values()))
        if route.startswith("issues/comments/"):
            number = int(route.split("/")[2])
            if "/reactions" in route:
                return [{"id": 90, "user": {"login": "sam"}}]
            return self.rows[number]
        return super().repo_api(route)

    def gh(self, *args: str, **kwargs: Any) -> str:
        if "/reactions" in args[1]:
            number = int(args[1].split("/comments/")[1].split("/")[0])
            marked = "POST" in args
            self.rows[number]["reactions"]["eyes"] = int(marked)
            if not marked:
                self.removed.append(number)
            return "{}"
        return str(super().gh(*args, **kwargs))


def test_a_claim_is_granted_once_and_marked(neon: Neon) -> None:
    github = LocalGitHub(comment(1, "/claim dot-abcd"))

    first = answer.answer(github, now=NOW)

    assert [row["status"] for row in first] == ["reserved"]
    assert "Accepted" in github.comments[7][0]["body"]
    assert answer.answer(github, now=NOW) == []


def test_the_actions_job_skips_a_command_answered_here(neon: Neon) -> None:
    row = comment(1, "/claim dot-abcd")
    github = LocalGitHub(row)
    answer.answer(github, now=NOW)
    payload = {
        "action": "created",
        "sender": {"login": "sam", "type": "User"},
        "issue": {"number": 7},
        "comment": row,
    }

    late = labelclaims.handle(github, "issue_comment", payload, {"GITHUB_ACTOR": "sam"})

    assert late == {"status": "ignored", "reason": "already answered"}


@pytest.mark.parametrize(
    "row",
    [
        comment(1, "/claim dot-abcd", login="someone-else"),
        comment(1, "/claim dot-abcd", updated_at="2026-12-22T05:55:00Z"),
        comment(1, "/claim dot-abcd", created_at="2026-12-22T01:00:00Z"),
        comment(1, "/claim dot-abcd", reactions={"eyes": 1}),
        comment(1, "I will /claim this"),
    ],
    ids=["another account", "edited", "old", "answered", "not a command"],
)
def test_only_own_fresh_untouched_commands_are_answered(row: dict[str, Any]) -> None:
    assert answer.pending(LocalGitHub(row), login="sam", now=NOW) == []


def test_a_failed_answer_is_given_back_and_does_not_stop_the_next(
    neon: Neon, monkeypatch: pytest.MonkeyPatch
) -> None:
    github = LocalGitHub(comment(1, "/claim dot-abcd"), comment(2, "/help"))

    def broken(*_: object, **__: object) -> dict[str, object]:
        raise RuntimeError("down")

    monkeypatch.setattr(labelclaims, "request", broken)

    results = answer.answer(github, now=NOW)

    assert [row["status"] for row in results] == ["failed", "answered"]
    assert github.removed == [1]


def test_the_owner_comment_is_the_one_status_comment(neon: Neon) -> None:
    github = LocalGitHub()
    status_comment(github, 7, ["one"])
    github.comments[7][0].update(user={"login": "sam"}, author_association="OWNER")
    status_comment(github, 7, ["two"])
    assert len(github.comments[7]) == 1

    github.comments[7][0].update(author_association="NONE", body=STATUS_MARKER)
    status_comment(github, 7, ["three"])
    assert len(github.comments[7]) == 2
