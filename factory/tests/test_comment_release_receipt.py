"""External comment release receipts fence retries, successors and trusted handoff."""

from __future__ import annotations

import importlib
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from tests import turso_support

ledger = importlib.import_module("factory_turso_external")


def reserve(repo, actor="alice", client="agent.alpha"):
    row = ledger.reserve_external(
        repo,
        actor,
        client,
        [7],
        target="issue:7",
        action="implement",
        head=None,
        observed_wip=0,
        wip_limit=8,
        offer_at=datetime.now(UTC).isoformat(),
    )
    assert row["status"] == "reserved"
    return row


def test_release_is_fenced_and_replay_does_not_end_successor(tmp_path: Path, monkeypatch):
    with turso_support.bound("file", tmp_path / "state.sqlite", monkeypatch) as (db, repo):
        old = reserve(repo)
        db.batch(
            [("UPDATE factory_lease SET acquired_at=unixepoch()-60 WHERE repo=:r", {"r": repo})]
        )
        rel = importlib.import_module("factory_turso_comment_release")
        args = dict(
            repo=repo,
            actor="alice",
            client="agent.alpha",
            number=7,
            comment_id=42,
            created_at=datetime.now(UTC).isoformat(),
            claim_id=old["claim_id"],
            evidence="https://github.com/" + repo + "/pull/9",
            head="a" * 40,
            metadata="b" * 64,
        )
        assert rel.begin(**{**args, "actor": "wrong"}) is None
        assert rel.begin(**{**args, "client": "agent.other"}) is None
        assert ledger.external_holder(repo, 7)["claim_id"] == old["claim_id"]
        row = rel.begin(**args)
        assert row["claim_id"] == old["claim_id"]
        assert row["evidence_metadata"] == "b" * 64
        assert ledger.external_holder(repo, 7) is None
        new = reserve(repo)
        assert rel.begin(**{**args, "metadata": "c" * 64}) == row
        calls = []
        assert rel.publish(repo, row, 9, lambda: calls.append(1)).state == "published"
        assert rel.publish(repo, row, 9, lambda: calls.append(2)).state == "already-published"
        assert calls == [1]
        assert ledger.external_holder(repo, 7)["claim_id"] == new["claim_id"]


def test_expired_or_younger_claim_is_not_released(tmp_path: Path, monkeypatch):
    with turso_support.bound("file", tmp_path / "state.sqlite", monkeypatch) as (db, repo):
        row = reserve(repo)
        rel = importlib.import_module("factory_turso_comment_release")
        args = dict(
            repo=repo,
            actor="alice",
            client="agent.alpha",
            number=7,
            comment_id=43,
            claim_id=row["claim_id"],
            evidence="",
            head="",
        )
        assert rel.begin(**args, created_at="2020-01-01T00:00:00Z") is None
        db.batch(
            [
                (
                    "UPDATE factory_lease SET acquired_at=unixepoch()-60,"
                    "expires_at=unixepoch()-1 WHERE repo=:r",
                    {"r": repo},
                )
            ]
        )
        assert rel.begin(**args, created_at=datetime.now(UTC).isoformat()) is None
        assert ledger.external_holder(repo, 7)["claim_id"] == row["claim_id"]


def test_busy_evidence_pr_and_failed_verification_leave_it_retryable(tmp_path: Path, monkeypatch):
    with turso_support.bound("file", tmp_path / "state.sqlite", monkeypatch) as (db, repo):
        old = reserve(repo)
        db.batch(
            [("UPDATE factory_lease SET acquired_at=unixepoch()-60 WHERE repo=:r", {"r": repo})]
        )
        rel = importlib.import_module("factory_turso_comment_release")
        receipt = rel.begin(
            repo=repo,
            actor="alice",
            client="agent.alpha",
            number=7,
            comment_id=51,
            created_at=datetime.now(UTC).isoformat(),
            claim_id=old["claim_id"],
            evidence=f"https://github.com/{repo}/pull/9",
            head="a" * 40,
        )
        other = ledger.reserve_external(
            repo,
            "bob",
            "agent.b",
            [9],
            target="pr:9",
            action="review",
            head="a" * 40,
            observed_wip=0,
            wip_limit=8,
            offer_at=datetime.now(UTC).isoformat(),
        )
        assert other["status"] == "reserved"

        def unexpected():
            pytest.fail("must not enter a held PR's handoff")

        assert rel.publish(repo, receipt, 9, unexpected).state == "evidence-target-held"
        assert ledger.external_holder(repo, 9)["claim_id"] == other["claim_id"]
        ledger.external_lease_action(repo, "bob", "agent.b", other["claim_id"], operation="release")

        for error, status, reason in [
            (
                ValueError("evidence PR head changed since release; private detail"),
                "refused",
                "the PR head does not match this release",
            ),
            (
                ValueError("no current exact-head review summary by the claimant"),
                "refused",
                "no decisive review verdict matches this release",
            ),
            (
                json.JSONDecodeError("malformed", "private payload", 0),
                "retryable",
                "verification returned unreadable evidence",
            ),
            (
                RuntimeError("private verifier detail"),
                "retryable",
                "verification could not complete",
            ),
        ]:

            def reject():
                raise error

            result = rel.publish(repo, receipt, 9, reject)
            assert (result.state, result.reason) == (status, reason)
            assert rel.read(repo, 51) == receipt
            assert not turso_support.core.event_exists(db, receipt["event_id"] + ":published")

        assert (
            rel.publish(repo, {**receipt, "evidence_head": "c" * 40}, 9, unexpected).state
            == "refused"
        )
        calls = []
        assert rel.publish(repo, receipt, 9, lambda: calls.append(1)).state == "published"
        assert rel.publish(repo, receipt, 9, unexpected).state == "already-published"
        assert calls == [1]


def test_linked_issue_can_release_the_owned_pr_and_all_covered_targets(tmp_path: Path, monkeypatch):
    with turso_support.bound("file", tmp_path / "state.sqlite", monkeypatch) as (db, repo):
        old = ledger.reserve_external(
            repo,
            "alice",
            "agent.alpha",
            [7, 9],
            target="pr:9",
            action="review-findings",
            head="a" * 40,
            observed_wip=0,
            wip_limit=8,
            offer_at=datetime.now(UTC).isoformat(),
        )
        assert old["status"] == "reserved"
        db.batch(
            [("UPDATE factory_lease SET acquired_at=unixepoch()-60 WHERE repo=:r", {"r": repo})]
        )
        rel = importlib.import_module("factory_turso_comment_release")
        args = dict(
            repo=repo,
            actor="alice",
            client="agent.alpha",
            number=7,
            comment_id=61,
            created_at=datetime.now(UTC).isoformat(),
            claim_id=old["claim_id"],
            evidence="",
            head="",
        )
        assert rel.begin(**{**args, "actor": "bob"}) is None
        assert rel.begin(**{**args, "client": "agent.other"}) is None
        assert rel.begin(**{**args, "number": 8}) is None
        assert ledger.external_holder(repo, 7)["claim_id"] == old["claim_id"]
        assert ledger.external_holder(repo, 9)["claim_id"] == old["claim_id"]
        receipt = rel.begin(**args)
        assert receipt and receipt["number"] == 7 and receipt["target"] == "pr:9"
        assert ledger.external_holder(repo, 7) is None
        assert ledger.external_holder(repo, 9) is None
        successor = reserve(repo, "bob", "agent.other")
        assert rel.begin(**args) == receipt
        assert ledger.external_holder(repo, 7)["claim_id"] == successor["claim_id"]
        assert ledger.external_holder(repo, 9) is None


def test_publication_fence_lost_does_not_remove_successor(tmp_path: Path, monkeypatch):
    rel = importlib.import_module("factory_turso_comment_release")
    with turso_support.bound("file", tmp_path / "state.sqlite", monkeypatch) as (db, repo):
        old = reserve(repo)
        db.batch([("UPDATE factory_lease SET acquired_at=unixepoch()-60", {})])
        receipt = rel.begin(
            repo=repo,
            actor="alice",
            client="agent.alpha",
            number=7,
            comment_id=81,
            created_at=datetime.now(UTC).isoformat(),
            claim_id=old["claim_id"],
            evidence=f"https://github.com/{repo}/pull/9",
            head="a" * 40,
        )
        assert receipt is not None

        def replace_fence():
            db.batch(
                [
                    (
                        "UPDATE factory_lease SET claim_id='successor', external=1 WHERE number=9",
                        {},
                    )
                ]
            )

        assert rel.publish(repo, receipt, 9, replace_fence).state == "publication-fence-lost"
        assert not rel.status_unowned(repo, 9)
        assert not turso_support.core.event_exists(db, receipt["event_id"] + ":published")
        assert rel.publish(repo, receipt, 9, lambda: pytest.fail("unexpected retry")).state == (
            "evidence-target-held"
        )
