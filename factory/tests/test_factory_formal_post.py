"""The factory's formal approval never comes from the PR's own author."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".github" / "scripts"))

import factory_adopter
import factory_approval_policy as policy
import factory_formal_post as formal_post

HEAD = "a" * 40


@pytest.fixture(autouse=True)
def identities(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/widgets")
    monkeypatch.setenv("FACTORY_FORMAL_REVIEWER", "reviewer")
    monkeypatch.setenv("FACTORY_REVIEWER_TOKEN", "reviewer-token")
    monkeypatch.setenv("FACTORY_OWNER_REVIEWER_TOKEN", "owner-token")
    path = tmp_path / "config.toml"
    path.write_text(
        '[repository]\nowner = "owner"\nname = "widgets"\n'
        '[identities]\nalternate_reviewer = "owner"\n'
    )
    monkeypatch.setenv("ROTISSERIE_CONFIG", str(path))
    factory_adopter.load_config.cache_clear()
    yield path
    factory_adopter.load_config.cache_clear()


def controller(
    author: str,
    standing: dict[str, object] | None = None,
    *,
    repo: str = "owner/widgets",
    token_login: str = "owner",
) -> Any:
    posts: list[tuple[dict[str, Any], str]] = []

    def gh_json(args: list[str], *, input_json: Any = None, env: dict[str, str]) -> object:
        if args == ["api", "user"]:
            assert env["GH_TOKEN"] == "owner-token"
            return {"login": token_login}
        posts.append((input_json, env["GH_TOKEN"]))
        return {"id": 1}

    return SimpleNamespace(
        REPO=repo,
        posts=posts,
        repo_fetch=None,
        pr_json=lambda pr: {"author": {"login": author}, "headRefOid": HEAD},
        gh_json=gh_json,
        json_object=lambda value: value,
        factory_approval=SimpleNamespace(formal_pr_approval=lambda *_a: standing),
    )


@pytest.mark.parametrize(
    ("author", "token"),
    [
        ("owner", "reviewer-token"),
        ("app/factory", "reviewer-token"),
        ("reviewer", "owner-token"),
    ],
)
def test_the_approving_account_is_never_the_author(author: str, token: str) -> None:
    ctl = controller(author)

    assert formal_post.submit(ctl, 7, HEAD, {"worker-1"})

    [(payload, used)] = ctl.posts
    assert used == token
    assert payload["event"] == "APPROVE" and payload["commit_id"] == HEAD


def test_nothing_is_posted_without_the_needed_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FACTORY_OWNER_REVIEWER_TOKEN")
    ctl = controller("reviewer")

    assert not formal_post.submit(ctl, 7, HEAD, {"worker-1"})
    assert ctl.posts == []


def test_a_rejection_on_this_head_stands() -> None:
    ctl = controller("owner", {"approved": False, "reviewed_sha": HEAD})

    assert not formal_post.submit(ctl, 7, HEAD, {"worker-1"})
    assert ctl.posts == []


def review(login: str) -> dict[str, object]:
    return {"user": {"login": login}, "state": "APPROVED", "commit_id": HEAD, "id": 1}


def test_the_owner_approval_counts_only_when_the_reviewer_wrote_the_pr() -> None:
    by_owner = [review("owner")]

    assert policy.pr_level_review_state(by_owner, author_login="reviewer")
    assert policy.formal_approval(by_owner, head=HEAD, author_login="reviewer")
    assert policy.pr_level_review_state(by_owner, author_login="someone") is None
    assert policy.pr_level_review_state([review("reviewer")], author_login="reviewer") is None


@pytest.mark.parametrize("repo", ["owner/other", "acme/widgets"])
def test_other_adopters_cannot_post_collision_approval(
    monkeypatch: pytest.MonkeyPatch, repo: str
) -> None:
    # Even if an alternate token and arbitrary env override exist, policy has
    # not authorized that adopter. Use the real target slug, not ambient repo.
    monkeypatch.setenv("FACTORY_ALTERNATE_FORMAL_REVIEWER", repo.split("/")[0])
    ctl = controller("reviewer", repo=repo)
    assert not formal_post.submit(ctl, 7, HEAD, {"worker-1"})
    assert ctl.posts == []
    by_owner = [review(repo.split("/")[0])]
    assert policy.pr_level_review_state(by_owner, author_login="reviewer", repo=repo) is None
    assert policy.formal_approval(by_owner, head=HEAD, author_login="reviewer", repo=repo) is None


def test_owner_token_without_explicit_opt_in_cannot_post(identities):
    identities.write_text('[repository]\nowner = "owner"\nname = "widgets"\n')
    factory_adopter.load_config.cache_clear()
    ctl = controller("reviewer")
    assert not formal_post.submit(ctl, 7, HEAD, {"worker-1"})
    assert ctl.posts == []


def test_mismatched_owner_credential_cannot_post() -> None:
    ctl = controller("reviewer", token_login="other-account")
    assert not formal_post.submit(ctl, 7, HEAD, {"worker-1"})
    assert ctl.posts == []
