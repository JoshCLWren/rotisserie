"""``baste re-age``: the console side; the core has its own tests in factory/."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from test_factory_console import REPO, FakeGitHub, fake, invoke  # type: ignore[import-not-found]

from rotisserie.factory_console import runtime
from rotisserie.factory_console.service import re_age, sync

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


def test_stale_re_ages_what_the_age_check_names(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    routes(fake)
    monkeypatch.setattr(sync, "load_ledger", lambda: (Ledger(), ""))
    monkeypatch.setattr(re_age, "stale", lambda repository: [7] if repository == REPO else [])
    code, out = invoke(["re-age", "--stale", "--dry-run"])
    assert code == 0 and "PR #7: would become one commit" in out


@pytest.mark.parametrize("arguments", [[], ["7", "--stale"]])
def test_it_wants_numbers_or_stale_but_not_both(fake: FakeGitHub, arguments: list[str]) -> None:
    code, out = invoke(["re-age", *arguments])
    assert code != 0 and "or use --stale" in out
    assert fake.calls == []


def test_the_real_age_check_names_old_pulls_oldest_first(monkeypatch: pytest.MonkeyPatch) -> None:
    """The check runs in process from files the installed package carries (#771)."""
    age_check = runtime.module("stale_pr_decay")

    def pull(number: int, created: str) -> dict[str, object]:
        labels = [{"name": "factory"}]
        ref = f"factory/1-{number}-x"
        return {"number": number, "state": "OPEN", "title": "", "body": "", "labels": labels,
                "headRefName": ref, "createdAt": created, "mergedAt": None}  # fmt: skip

    now = datetime.now(UTC)
    pulls = [
        pull(7, (now - timedelta(days=9)).isoformat()),
        pull(8, now.isoformat()),
        pull(9, (now - timedelta(days=20)).isoformat()),
    ]
    monkeypatch.setattr(age_check, "list_factory_prs", lambda now_epoch=None: pulls)
    monkeypatch.setattr(age_check, "get_pr_comments", lambda number: [])
    assert re_age.stale(REPO) == [9, 7]
    assert "stale_pr_decay" in runtime.RUNTIME_SOURCES


def test_a_failed_age_check_changes_nothing(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(now_epoch: int | None = None) -> list[dict[str, object]]:
        raise RuntimeError("GitHub said no")

    monkeypatch.setattr(runtime.module("stale_pr_decay"), "list_factory_prs", refuse)
    code, out = invoke(["re-age", "--stale"])
    assert code != 0 and "GitHub said no" in out
    assert fake.calls == []


def test_nothing_stale_is_a_clean_finish(fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch) -> None:
    def unread() -> tuple[Ledger, str]:
        raise AssertionError("claims are not needed")

    monkeypatch.setattr(sync, "load_ledger", unread)
    monkeypatch.setattr(re_age, "stale", lambda repository: [])
    code, out = invoke(["re-age", "--stale"])
    assert code == 0 and "past the age limit" in out
    assert fake.calls == []
