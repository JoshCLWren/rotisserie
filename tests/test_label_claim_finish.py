"""Label-claim finish classification: release vs hand-off (comic-pile #7446).

Removing ``factory:claimed`` is the claimant's "finished" signal. Evidence
decides: a repair claim whose PR head moved since the claim hands off; one
with no new commit (or no recorded claimed head) must release. Before the
fix, the store holder dropped the claimed head, so every finish looked like
a hand-off, the hand-off was refused ("no new commit"), and the label was
restored — the claim could not be ended by removing its label.
"""

from __future__ import annotations

from typing import Any, cast

import pytest
from test_label_claims import (  # type: ignore[import-not-found]
    ACTIONS_ENV,
    REPO,
    FakeGitHub,
    Neon,
    event,
)

from rotisserie.factory_console.github import GitHub
from rotisserie.factory_console.service import external, labelclaims


class PrGitHub(FakeGitHub):  # type: ignore[misc]
    """FakeGitHub that also answers PR reads with a live head SHA."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.heads: dict[int, str] = {}

    def repo_api(self, route: str) -> Any:
        if route.startswith("pulls/"):
            number = int(route.split("/")[1])
            row = self._row(number)
            row["head"] = {"sha": self.heads.get(number, ""), "ref": "work"}
            return row
        return super().repo_api(route)


@pytest.fixture
def neon(monkeypatch: pytest.MonkeyPatch) -> Neon:
    store = Neon()
    monkeypatch.setattr(external, "reserve_target", store.reserve)
    monkeypatch.setattr(external, "holder", store.holder)
    monkeypatch.setattr(external, "claim_action", store.action)
    return store


def _repair_claim(neon: Neon, github: PrGitHub, head: str) -> None:
    """A review-findings claim on PR 9, fenced at ``head`` (the store shape)."""
    github.kinds[9] = "pr"
    github.heads[9] = head
    labelclaims.handle(
        cast(GitHub, github), "issues", event("factory:claimed", "labeled", 9), dict(ACTIONS_ENV)
    )
    neon.claims[9].update(action="review-findings", head=head, target="pr:9", targets=[9])


def _finish(github: PrGitHub) -> dict[str, object]:
    github.items[9].discard("factory:claimed")
    return labelclaims.handle(
        cast(GitHub, github), "issues", event("factory:claimed", "unlabeled", 9), dict(ACTIONS_ENV)
    )


def test_finish_without_new_commit_releases_the_claim(neon: Neon) -> None:
    # Claim at T, no new commit, label removed: release, label stays off.
    github = PrGitHub({9: {"factory", "factory:changes-requested", "factory:claimed"}})
    _repair_claim(neon, github, "a" * 40)
    result = _finish(github)
    assert result["operation"] == "release"
    assert neon.claims == {}
    assert "factory:claimed" not in github.items[9]
    assert (
        "No evidence was found, so the claim was released unchanged."
        in github.comments[9][0]["body"]
    )
    assert github.dispatched[-1] == {
        "workflow": labelclaims.DISPATCH,
        "target": "issue:9",
        "action": "advance",
    }


def test_finish_without_a_recorded_head_releases_instead_of_resurrecting(neon: Neon) -> None:
    # A holder row that lost the claimed head cannot prove a new commit, so
    # finishing must release, never loop hand-off -> refused -> label restored.
    github = PrGitHub({9: {"factory", "factory:changes-requested", "factory:claimed"}})
    _repair_claim(neon, github, "a" * 40)
    neon.claims[9]["head"] = None
    result = _finish(github)
    assert result["operation"] == "release"
    assert neon.claims == {}
    assert "factory:claimed" not in github.items[9]


def test_finish_with_new_commit_still_hands_off(neon: Neon) -> None:
    github = PrGitHub({9: {"factory", "factory:changes-requested", "factory:claimed"}})
    _repair_claim(neon, github, "a" * 40)
    github.heads[9] = "b" * 40
    result = _finish(github)
    assert result["operation"] == "handoff"
    assert neon.claims == {}
    assert "factory:claimed" not in github.items[9]
    assert REPO in str(result["evidence"])
