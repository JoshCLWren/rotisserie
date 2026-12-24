"""Review handoff uses the latest decisive review after its offer."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, cast

import pytest

from rotisserie.factory_console.github import GitHub
from rotisserie.factory_console.service import external_handoff as handoff

HEAD = "a" * 40
OFFERED = "2026-12-20T12:00:00+00:00"
URL = "https://github.com/owner/repo/pull/12"


def review(
    number: int,
    state: str,
    submitted_at: str = "2026-12-20T12:01:00Z",
) -> dict[str, Any]:
    return {
        "id": number,
        "user": {"login": "alice"},
        "commit_id": HEAD,
        "state": state,
        "submitted_at": submitted_at,
    }


class FakeGitHub:
    repo = "owner/repo"

    def __init__(self, *reviews: dict[str, Any]) -> None:
        self.reviews = reviews

    def repo_api(self, route: str) -> dict[str, Any]:
        if route == "pulls/12":
            return {
                "state": "open",
                "draft": False,
                "title": "Fix",
                "body": "Closes #7",
                "labels": [
                    {"name": name} for name in ("factory", "factory:review", "factory:unowned")
                ],
                "head": {"sha": HEAD, "ref": "work-7"},
            }
        if route == "issues/7":
            return {"state": "open", "labels": []}
        raise AssertionError(route)

    def gh(self, *args: str) -> str:
        assert args == ("api", "--paginate", "--slurp", "repos/owner/repo/pulls/12/reviews")
        return json.dumps([list(self.reviews)])


def choose(github: FakeGitHub, evidence: str = URL) -> dict[str, Any] | None:
    return handoff._claimant_review(
        cast(GitHub, github), 12, HEAD, "alice", evidence, offer_at=OFFERED
    )


@pytest.mark.parametrize(
    ("old", "new"),
    [("APPROVED", "CHANGES_REQUESTED"), ("CHANGES_REQUESTED", "APPROVED")],
)
def test_explicit_review_cannot_select_a_superseded_verdict(old: str, new: str) -> None:
    github = FakeGitHub(review(1, old), review(2, new, "2026-12-20T12:02:00Z"))
    with pytest.raises(ValueError, match="latest decisive"):
        choose(github, URL + "#pullrequestreview-1")
    assert choose(github, URL + "#pullrequestreview-2") == review(2, new, "2026-12-20T12:02:00Z")


def test_pre_offer_review_cannot_finish_new_claim() -> None:
    github = FakeGitHub(review(1, "APPROVED", "2026-12-20T11:59:59Z"))
    # No current formal evidence: allow the normal trusted summary path.
    assert choose(github) is None
    with pytest.raises(ValueError, match="latest decisive"):
        choose(github, URL + "#pullrequestreview-1")


@pytest.mark.parametrize("timestamp", ["", "invalid", "2026-12-20T12:01:00"])
def test_review_with_unusable_submission_time_cannot_finish_claim(timestamp: str) -> None:
    github = FakeGitHub(review(1, "CHANGES_REQUESTED", timestamp))
    with pytest.raises(ValueError, match="submission time"):
        choose(github)


def test_fresh_review_is_not_superseded_by_nondecisive_comment_or_other_head() -> None:
    fresh = review(1, "APPROVED")
    comment = review(2, "COMMENTED")
    other_head = {**review(3, "CHANGES_REQUESTED"), "commit_id": "b" * 40}
    other_actor = {**review(4, "CHANGES_REQUESTED"), "user": {"login": "bob"}}
    github = FakeGitHub(fresh, comment, other_head, other_actor)
    assert choose(github) == fresh
    assert choose(github, URL + "#pullrequestreview-1") == fresh


def test_stale_explicit_review_never_reaches_the_trusted_handoff_recorder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    github = FakeGitHub(
        review(1, "APPROVED"), review(2, "CHANGES_REQUESTED", "2026-12-20T12:02:00Z")
    )
    claim = {
        "target": "pr:12",
        "action": "review",
        "head": HEAD,
        "targets": [7, 12],
        "client": "label",
        "actor": "alice",
        "claim_id": "fixture-only",
        "offer_at": OFFERED,
    }

    def no_recorder(*args: object) -> None:
        pytest.fail("stale verdict reached the trusted recorder")

    monkeypatch.setattr(handoff, "_review_recorder", no_recorder)
    with pytest.raises(ValueError, match="latest decisive"):
        handoff._verify_and_project_handoff(
            cast(GitHub, github), claim, URL + "#pullrequestreview-1", {"GITHUB_ACTIONS": "true"}
        )


def test_owner_review_url_uses_one_fenced_summary_history(monkeypatch: pytest.MonkeyPatch) -> None:
    github = FakeGitHub()
    url = URL + "#pullrequestreview-7"
    calls: list[dict[str, Any]] = []
    recorder = SimpleNamespace(record_summary=lambda **fields: calls.append(fields))
    monkeypatch.setattr(handoff, "_review_recorder", lambda *_args: recorder)
    receipt = handoff._verify_and_project_handoff(
        cast(GitHub, github),
        {
            "target": "pr:12",
            "action": "review",
            "head": HEAD,
            "targets": [7, 12],
            "client": "label",
            "actor": "owner",
            "claim_id": "fixture",
            "offer_at": OFFERED,
        },
        url,
        {"GITHUB_ACTIONS": "true"},
    )
    assert receipt is not None
    assert receipt["head"] == HEAD and receipt["claim_id"] == "fixture"
    assert calls[0]["offer_at"] == OFFERED and calls[0]["evidence"] == url
