"""Label claims must not confer override; explicit human override is preserved."""

from __future__ import annotations

from typing import Any, cast

import pytest

from rotisserie.factory_console.github import GitHub
from rotisserie.factory_console.service import external, frontier, labelclaims, labels
from tests.test_label_claims import ACTIONS_ENV, NOW, FakeGitHub, Neon, event, snapshot


@pytest.fixture
def neon(monkeypatch: pytest.MonkeyPatch) -> Neon:
    store = Neon()
    monkeypatch.setattr(external, "reserve_target", store.reserve)
    monkeypatch.setattr(external, "holder", store.holder)
    monkeypatch.setattr(external, "claim_action", store.action)
    return store


@pytest.fixture(autouse=True)
def no_neon_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(frontier, "_active_leases", lambda repo: ({}, ""))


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


# Doctor: override provenance can never be trusted past the event history's end ------


def override_events(*rows: tuple[str, str]) -> list[dict[str, Any]]:
    return [
        {
            "event": "labeled",
            "label": {"name": "factory:override"},
            "actor": {"login": actor},
            "created_at": stamp,
        }
        for actor, stamp in rows
    ]


def test_doctor_holds_override_provenance_when_events_may_be_truncated() -> None:
    # GitHub stops listing events on a busy item: an older bot add can be the
    # last listed event while a newer human override is missing. updated_at is
    # never older than that add, so it must veto the bot guess.
    github = FakeGitHub({7: {"factory", "factory:review", "factory:unowned", "factory:override"}})
    github.events[7] = override_events(("github-actions[bot]", "2026-11-01T00:00:00Z"))
    github.updated[7] = "2026-11-02T00:00:00Z"
    report = labels.repair(cast(GitHub, github), now=NOW, snapshot=snapshot())
    assert "factory:override" in github.items[7]
    assert report.holds == [
        {"target": "issue:7", "holds": ["factory:override provenance unknown: left as is"]}
    ]


def test_doctor_removes_bot_added_override_when_events_are_current() -> None:
    github = FakeGitHub({7: {"factory", "factory:review", "factory:unowned", "factory:override"}})
    github.events[7] = override_events(("github-actions[bot]", "2026-11-01T00:00:00Z"))
    github.updated[7] = "2026-11-01T00:00:00Z"
    report = labels.repair(cast(GitHub, github), now=NOW, snapshot=snapshot())
    assert "factory:override" not in github.items[7]
    assert report.holds == []


def test_doctor_preserves_human_added_override_when_events_are_current() -> None:
    github = FakeGitHub({7: {"factory", "factory:review", "factory:unowned", "factory:override"}})
    github.events[7] = override_events(
        ("github-actions[bot]", "2026-11-01T00:00:00Z"),
        ("alice", "2026-11-02T00:00:00Z"),
    )
    github.updated[7] = "2026-11-02T00:00:00Z"
    report = labels.repair(cast(GitHub, github), now=NOW, snapshot=snapshot())
    assert "factory:override" in github.items[7]
    assert report.holds == []
