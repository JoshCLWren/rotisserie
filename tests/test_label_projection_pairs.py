"""Shadow previews the same linked claims enforce resolves, without revoking either."""

import importlib

import pytest
from test_label_projection import (  # type: ignore[import-not-found]
    REPO,
    FakeGitHub,
    run,
    turso_core,
)
from test_label_projection import store as store


@pytest.mark.usefixtures("store")
@pytest.mark.parametrize("older_number", [1, 2])
@pytest.mark.parametrize("fails", [False, True])
def test_shadow_previews_the_same_older_claim_enforce_releases(
    older_number: int, fails: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger = importlib.import_module("factory_state_ledger")
    core = turso_core()

    def reserve(actor: str, client: str, number: int, target: str) -> str:
        claim = ledger.reserve_external(
            REPO,
            actor,
            client,
            [number],
            target=target,
            action="review",
            head=None,
            observed_wip=0,
            wip_limit=8,
            offer_at="2026-11-22T00:00:00+00:00",
        )
        assert claim["status"] == "reserved"
        return str(claim["claim_id"])

    older = reserve("alice", "agent.old", 1, "issue:1")
    newer = reserve("bob", "agent.new", 2, "pr:2")
    if older_number == 2:
        older, newer = newer, older
    newer_number = 3 - older_number
    older_target = "issue:1" if older_number == 1 else "pr:2"
    core.store().batch(
        [
            (
                "UPDATE factory_lease SET acquired_at = 100 WHERE claim_id = :claim",
                {"claim": older},
            ),
            (
                "UPDATE factory_lease SET acquired_at = 200 WHERE claim_id = :claim",
                {"claim": newer},
            ),
        ]
    )
    github = FakeGitHub({1: ["factory", "agent:old"], 2: ["factory", "agent:new"]})
    github.items[2].update({"body": "Closes #1", "pull_request": {}})

    reason = f"one claim covers an issue and its pull request: #{newer_number} is the newer claim"
    shadow = run(github, "shadow")
    assert shadow["would_revoke"] == [
        {
            "target": older_target,
            "reason": reason,
        }
    ]
    assert shadow["resolved"] == [] and github.writes == []
    assert ledger.external_holder(REPO, older_number)["claim_id"] == older
    assert ledger.external_holder(REPO, newer_number)["claim_id"] == newer

    if fails:

        def refuse(*args: object, **kwargs: object) -> None:
            raise RuntimeError("test revoke refusal")

        monkeypatch.setattr(ledger, "revoke_external", refuse)

    report = run(github, "enforce")

    assert ledger.external_holder(REPO, newer_number)["claim_id"] == newer
    if fails:
        assert report["resolved"] == [
            {"target": older_target, "status": "failed", "reason": "test revoke refusal"}
        ]
        assert ledger.external_holder(REPO, older_number)["claim_id"] == older
    else:
        assert report["resolved"] == [{"target": older_target, "status": "revoked", "reason": ""}]
        assert ledger.external_holder(REPO, older_number) is None
