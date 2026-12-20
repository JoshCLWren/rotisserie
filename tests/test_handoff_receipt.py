"""Accept and publication receipts for factory handoffs (issue #735)."""

from __future__ import annotations

from datetime import UTC, datetime

from rotisserie.factory_console.service import handoff_receipt as receipt

NOW = datetime(2026, 12, 20, 18, 0, tzinfo=UTC)
CLAIM = "123e4567-e89b-12d3-a456-426614174000"
HEAD = "a" * 40
OTHER = "b" * 40
GOOD_LABELS = {"factory", "factory:review", "factory:unowned", "via:local/model-a"}


def publication(**overrides: object) -> receipt.Receipt:
    values: dict[str, object] = {
        "target": "issue:7",
        "worker": "alice",
        "expected_head": HEAD,
        "actual_head": HEAD,
        "body": "Closes #7",
        "issue": 7,
        "labels": GOOD_LABELS,
        "commit_models": ("model-a",),
        "declared_model": "model-a",
        "author_lane": "via:local/model-a",
        "checks": "waiting",
    }
    return receipt.validate_publication(**{**values, **overrides})  # type: ignore[arg-type]


# Accept receipts -------------------------------------------------------------------


def test_controller_accept_records_target_worker_mode_and_observed_head() -> None:
    answer = receipt.accept_controller(
        target="pr:12",
        actor="alice",
        client="codebuff-phone",
        claim_id=CLAIM,
        expires_at="2026-12-20T18:30:00+00:00",
        head=HEAD,
        requested_client="codebuff-phone",
        requested_claim_id=CLAIM,
        now=NOW,
    )
    assert answer.state == receipt.ACCEPTED
    assert (answer.target, answer.worker, answer.mode, answer.head) == (
        "pr:12",
        "alice",
        receipt.MODE_CONTROLLER,
        HEAD,
    )
    assert answer.claim_id == CLAIM and answer.client == "codebuff-phone"
    assert answer.expires_at == "2026-12-20T18:30:00+00:00"


def test_controller_expired_claim_and_client_mismatch_are_rejected() -> None:
    expired = receipt.accept_controller(
        target="issue:7",
        actor="alice",
        client="codebuff-phone",
        claim_id=CLAIM,
        expires_at="2026-12-20T17:00:00+00:00",
        requested_client="codebuff-phone",
        requested_claim_id=CLAIM,
        now=NOW,
    )
    assert expired.state == receipt.REJECTED
    assert any("claim expired at 2026-12-20T17:00:00+00:00" in line for line in expired.blockers)
    wrong = receipt.accept_controller(
        target="issue:7",
        actor="alice",
        client="someone-else",
        claim_id=CLAIM,
        expires_at="2026-12-20T18:30:00+00:00",
        requested_client="codebuff-phone",
        requested_claim_id=CLAIM,
        now=NOW,
    )
    assert wrong.state == receipt.REJECTED
    assert any("client mismatch" in line for line in wrong.blockers)


def test_competing_ownership_second_accept_is_a_conflict_without_overwrite() -> None:
    answer = receipt.accept_manual(
        target="issue:7",
        worker="alice-b",
        labels={"factory", "agent:alice-a", "agent:alice-b"},
        head="",
    )
    assert answer.state == receipt.REJECTED
    assert any("competing ownership" in line for line in answer.blockers)
    assert "agent:alice-a" in answer.blockers[0] and "agent:alice-b" in answer.blockers[0]
    assert answer.next_owner.startswith("alice-b")


def test_two_workers_sharing_one_login_are_distinguished_by_agent_label() -> None:
    # One GitHub login, two workers: only the unique agent:<worker> label tells
    # them apart. The bare login is never accepted as ownership.
    first = receipt.accept_manual(
        target="issue:7", worker="alice-a", labels={"factory", "agent:alice-a"}, head=""
    )
    second = receipt.accept_manual(
        target="issue:7", worker="alice-b", labels={"factory", "agent:alice-a"}, head=""
    )
    bare = receipt.accept_manual(target="issue:7", worker="alice", labels={"factory"}, head="")
    assert first.state == receipt.ACCEPTED
    assert second.state == receipt.REJECTED
    assert any("not agent:alice-b" in line for line in second.blockers)
    assert bare.state == receipt.REJECTED
    assert any("shared GitHub login is not ownership" in line for line in bare.blockers)


def test_manual_accept_records_unknown_store_explicitly() -> None:
    answer = receipt.accept_manual(
        target="issue:7",
        worker="alice",
        labels={"factory", "agent:alice"},
        head="",
        store_error="ClaimStoreUnavailable",
    )
    assert answer.state == receipt.ACCEPTED
    assert answer.store_status == receipt.STORE_UNKNOWN
    assert any("not inferred free" in line for line in answer.notes)


def test_manual_accept_refuses_a_store_lease_held_by_someone_else() -> None:
    answer = receipt.accept_manual(
        target="issue:7",
        worker="alice",
        labels={"factory", "agent:alice"},
        head="",
        store_holder={
            "actor": "bob",
            "client": "codebuff",
            "claim_id": CLAIM,
            "expires_at": "soon",
        },
    )
    assert answer.state == receipt.REJECTED
    assert any("store lease held by @bob" in line for line in answer.blockers)


# Publication receipts ---------------------------------------------------------------


def test_moved_head_blocks_with_expected_and_actual_shas() -> None:
    answer = publication(actual_head=OTHER)
    assert answer.state == receipt.PUBLISHED
    assert not answer.verified
    assert any(f"expected {HEAD}, actual {OTHER}" in line for line in answer.blockers)
    assert answer.next_owner == "alice must hand off the new head"


def test_missing_labels_and_linkage_are_each_named() -> None:
    answer = publication(labels=set(), body="No linkage here", declared_model="")
    text = "\n".join(answer.blockers)
    assert "missing factory stage label" in text
    assert "missing standalone linkage for #7" in text
    assert answer.state == receipt.PUBLISHED and not answer.verified


def test_prose_embedded_linkage_fails_even_when_github_would_close_it() -> None:
    answer = publication(body="This PR, which closes #7, also tidies the docs.")
    assert any("prose-embedded issue linkage is not standalone" in line for line in answer.blockers)
    assert answer.linkage == "none"


def test_standalone_closes_is_full_and_part_of_is_partial() -> None:
    full = publication(body="Closes #7")
    partial = publication(body="Part of #7")
    assert full.linkage == "full" and not any("linkage" in b for b in full.blockers)
    assert partial.linkage == "partial"
    assert any("does not close the claimed issue" in line for line in partial.blockers)


def test_commit_provenance_must_match_the_declared_model_identity() -> None:
    answer = publication(commit_models=("model-b",), declared_model="model-a")
    assert answer.provenance == "mismatch"
    assert any("does not match the declared model model-a" in line for line in answer.blockers)


def test_pending_ci_is_published_not_verified() -> None:
    answer = publication(checks="waiting")
    assert answer.state == receipt.PUBLISHED
    assert answer.verified is False
    assert answer.next_owner == "factory CI"


def test_verified_needs_passed_checks_complete_evidence_and_gates() -> None:
    waiting = publication(checks="passed", gates_complete=False)
    complete = publication(checks="passed", gates_complete=True)
    assert waiting.state == receipt.PUBLISHED and not waiting.verified
    assert complete.state == receipt.VERIFIED and complete.verified
    assert complete.next_owner == "factory drain (merge authority)"


# Transition guard -------------------------------------------------------------------


def test_repeated_handoff_transition_writes_nothing_twice() -> None:
    wanted = publication(checks="waiting")
    first, wrote_first = receipt.transition(None, wanted)
    second, wrote_second = receipt.transition(first, wanted)
    assert wrote_first is True and wrote_second is False
    assert second == first and second.duplicate_writes == 0
    # The guard is the key comparison itself: same target/mode/state/head/blockers.
    assert second.key() == first.key()


def test_a_weaker_state_never_overwrites_a_verified_receipt() -> None:
    verified = publication(checks="passed", gates_complete=True)
    weaker = publication(checks="waiting")
    kept, wrote = receipt.transition(verified, weaker)
    assert wrote is False and kept.state == receipt.VERIFIED
