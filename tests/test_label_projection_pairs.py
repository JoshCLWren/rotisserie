"""Shadow previews the same linked claims enforce resolves, without revoking either."""

import importlib

import pytest
from test_label_projection import REPO, FakeGitHub, run, turso_core  # type: ignore[import-not-found]
from test_label_projection import store as store  # type: ignore[import-not-found]


@pytest.mark.usefixtures("store")
def test_shadow_previews_the_same_older_claim_enforce_releases() -> None:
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

    shadow = run(github, "shadow")
    assert shadow["would_revoke"] == [
        {
            "target": "issue:1",
            "reason": "one claim covers an issue and its pull request: #2 is the newer claim",
        }
    ]
    assert shadow["resolved"] == [] and github.writes == []
    assert ledger.external_holder(REPO, 1)["claim_id"] == older
    assert ledger.external_holder(REPO, 2)["claim_id"] == newer

    report = run(github, "enforce")

    assert report["resolved"] == [{"target": "issue:1", "status": "revoked", "reason": ""}]
    assert ledger.external_holder(REPO, 1) is None
    assert ledger.external_holder(REPO, 2) is not None
