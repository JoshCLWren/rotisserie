"""Label claims must not confer override; explicit human override is preserved."""

from __future__ import annotations

from typing import Any, cast

import pytest

from rotisserie.factory_console.github import GitHub
from rotisserie.factory_console.service import external, labelclaims
from tests.test_label_claims import ACTIONS_ENV, FakeGitHub, Neon, event


@pytest.fixture
def neon(monkeypatch: pytest.MonkeyPatch) -> Neon:
    store = Neon()
    monkeypatch.setattr(external, "reserve_target", store.reserve)
    monkeypatch.setattr(external, "holder", store.holder)
    monkeypatch.setattr(external, "claim_action", store.action)
    return store


def test_accepting_claim_does_not_add_implicit_override(neon: Neon) -> None:
    github = FakeGitHub({7: {"factory", "factory:unowned", "factory:claimed", "factory:available"}})
    result = labelclaims.handle(
        cast(GitHub, github), "issues", event("factory:claimed", "labeled"), dict(ACTIONS_ENV)
    )
    assert result["status"] == "reserved"
    assert "factory:override" not in github.items[7]


def test_accepting_claim_preserves_explicit_human_override(neon: Neon) -> None:
    github = FakeGitHub(
        {
            7: {
                "factory",
                "factory:unowned",
                "factory:claimed",
                "factory:available",
                "factory:override",
            }
        }
    )
    result = labelclaims.handle(
        cast(GitHub, github), "issues", event("factory:claimed", "labeled"), dict(ACTIONS_ENV)
    )
    assert result["status"] == "reserved"
    assert "factory:override" in github.items[7]


def test_handoff_does_not_add_implicit_override_to_evidence_pr(
    neon: Neon, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        labelclaims, "_evidence", lambda github, claim: "https://github.com/octocat/widgets/pull/12"
    )
    github = FakeGitHub({7: {"factory", "factory:unowned", "factory:claimed"}, 12: {"factory"}})
    labelclaims.handle(
        cast(GitHub, github), "issues", event("factory:claimed", "labeled"), dict(ACTIONS_ENV)
    )
    github.items[7].discard("factory:claimed")
    result = labelclaims.handle(
        cast(GitHub, github), "issues", event("factory:claimed", "unlabeled"), dict(ACTIONS_ENV)
    )
    assert result["operation"] == "handoff"
    assert "factory:override" not in github.items[12]


def test_accepting_claim_does_not_add_override_to_covered_issues(
    neon: Neon, monkeypatch: pytest.MonkeyPatch
) -> None:
    github = FakeGitHub(
        {
            7: {"factory", "factory:unowned", "factory:claimed", "factory:available"},
            8: {"factory", "factory:review"},
        }
    )
    original = neon.reserve

    def reserve(
        github: Any, *, client: str, environment: dict[str, str], target: str
    ) -> dict[str, object]:
        out = original(github, client=client, environment=environment, target=target)
        if out.get("status") == "reserved":
            out["targets"] = [7, 8]
        return out

    monkeypatch.setattr(external, "reserve_target", reserve)
    result = labelclaims.handle(
        cast(GitHub, github), "issues", event("factory:claimed", "labeled"), dict(ACTIONS_ENV)
    )
    assert result["status"] == "reserved"
    assert "factory:override" not in github.items[7]
    assert "factory:override" not in github.items[8]
