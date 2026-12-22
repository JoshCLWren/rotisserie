"""``baste re-age``: the console side; the core has its own tests in factory/."""

from __future__ import annotations

import pytest
from test_factory_console import REPO, FakeGitHub, fake, invoke  # type: ignore[import-not-found]

from rotisserie.factory_console.service import sync

__all__ = ["fake"]

HEAD, MAIN = "a" * 40, "b" * 40


class Ledger:
    def target_lease(self, repo: str, number: int) -> None:
        return None

    def acquire_operation_lease(self, repo: str, holder: str, number: int) -> str:
        raise AssertionError("a dry run takes no claim")


def routes(fake: FakeGitHub) -> None:
    pull = {
        "number": 7,
        "state": "open",
        "title": "Fix the shelf",
        "body": "",
        "created_at": "2026-12-01T10:00:00Z",
        "user": {"login": "ada"},
        "mergeable": True,
        "merge_commit_sha": "c" * 40,
        "head": {"sha": HEAD, "ref": "fix", "repo": {"full_name": REPO}},
        "base": {"ref": "main"},
        "labels": [],
    }
    merge = {"tree": {"sha": "both"}, "parents": [{"sha": MAIN}, {"sha": HEAD}]}
    fake.routes = {
        "pulls/7/reviews": [],
        r"pulls/7$": pull,
        r"pulls\?head": [],
        "git/ref/heads/main": {"object": {"sha": MAIN}},
        f"git/commits/{'c' * 40}": merge,
        f"git/commits/{MAIN}": {"tree": {"sha": "main"}},
    }


def test_a_dry_run_shows_the_plan_and_changes_nothing(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    routes(fake)
    monkeypatch.setattr(sync, "load_ledger", lambda: (Ledger(), ""))
    code, out = invoke(["re-age", "pr:7", "--dry-run"])
    assert code == 0, out
    assert "PR #7: would become one commit" in out and "nothing changed" in out
    methods = {call[call.index("--method") + 1] for call in fake.calls if "--method" in call}
    assert methods == {"GET"}


def test_it_refuses_when_claims_cannot_be_checked(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    routes(fake)
    monkeypatch.setattr(sync, "load_ledger", lambda: (None, "the store is not configured"))
    code, out = invoke(["re-age", "7"])
    assert code != 0 and "nothing was re-aged" in out
    assert fake.calls == []


def test_a_word_is_not_a_pull_request(fake: FakeGitHub) -> None:
    code, out = invoke(["re-age", "issue:7"])
    assert code != 0 and "pull requests are numbers" in out
