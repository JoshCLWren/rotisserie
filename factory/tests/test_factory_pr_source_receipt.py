"""Source-review routing and native merge authorization are different decisions."""

from __future__ import annotations

import factory_approval_policy as formal
import factory_review_history as history
import factory_review_policy as policy

PR = 17
OLD = "a" * 40
CURRENT = "b" * 40
BOT = {"login": "github-actions[bot]"}
T1 = "2026-12-24T10:00:01Z"
T2 = "2026-12-24T10:00:02Z"
T3 = "2026-12-24T10:00:03Z"


def comment(n, body, at=T1, login=None):
    return {
        "id": n,
        "created_at": at,
        "updated_at": at,
        "body": body,
        "user": {"login": login} if login else BOT,
        "author_association": "NONE",
    }


def marker(n, head=OLD, *, verdict="approve", at=T1, reviewer="external-test", login=None):
    return comment(
        n,
        policy.review_marker(pr=PR, head=head, producer=None, verdict=verdict, reviewer=reviewer),
        at,
        login,
    )


def evidence(n=2, head=OLD, at=T2):
    return comment(
        n,
        policy.reviewer_model_marker(
            pr=PR, head=head, reviewer_model="gpt-sol", reviewer_agent="external-test"
        ),
        at,
    )


def fetcher(comments, reviews=()):
    def fetch(path):
        return {
            f"issues/{PR}/comments?per_page=100&page=1": comments,
            f"pulls/{PR}/reviews?per_page=100&page=1": list(reviews),
            f"pulls/{PR}": {
                "user": {"login": "owner"},
                "head": {"sha": CURRENT},
                "state": "open",
                "draft": False,
            },
        }[path]

    return fetch


def state(comments, reviews=()):
    return history.pr_source_review_state("owner/repo", PR, fetcher(comments, reviews))


def test_changed_patch_keeps_original_outside_review_not_merge_authority():
    fetch = fetcher([marker(1), evidence()])
    found = history.pr_source_review_state("owner/repo", PR, fetch)
    assert found and found["approved"] and found["reviewed_sha"] == OLD
    assert found["review_id"] == 1 and found["reviewer"] == "external-test"
    assert found["source"] == "controller_comment" and found["submitted_at"] == T1
    assert history.formal_pr_approval("owner/repo", PR, fetch) is None


def test_later_trusted_repair_then_fresh_approval():
    rows = [marker(1), evidence(), marker(3, CURRENT, verdict="repair", at=T2)]
    assert state(rows)["approved"] is False
    assert state([*rows, marker(4, CURRENT, at=T3), evidence(5, CURRENT, T3)])["approved"]


def test_bad_or_forged_receipts_do_not_suppress_review():
    assert not state([marker(1, login="owner"), evidence()])
    assert not state([marker(1), evidence(), evidence()])
    assert not state([marker(1), {"id": 3}])
    assert state([marker(1), evidence(2, CURRENT)])["model"] is None
    forged = marker(3, CURRENT, verdict="repair", at=T3, login="untrusted")
    assert state([marker(1), evidence(), forged])["approved"]


def test_later_native_veto_or_dismissal_wins_and_neutral_comment_does_not():
    review = {
        "id": 10,
        "commit_id": OLD,
        "submitted_at": T3,
        "body": "",
        "user": {"login": formal.formal_reviewer()},
        "author_association": "MEMBER",
    }
    for verdict in ("CHANGES_REQUESTED", "DISMISSED"):
        assert not state([marker(1), evidence()], [{**review, "state": verdict}])["approved"]
    assert state([marker(1), evidence()], [{**review, "state": "COMMENTED"}])["approved"]


def test_self_review_is_not_a_source_receipt():
    mine = policy.head_contributor_marker(pr=PR, head=OLD, worker="42", epoch=123)
    assert not state([comment(1, mine), marker(2, reviewer="42")])


def test_edited_marker_or_dismissed_outside_review_cannot_be_replayed():
    assert not state([{**marker(1), "updated_at": T2}, evidence()])
    dismissed = {
        "id": 10,
        "commit_id": OLD,
        "submitted_at": T1,
        "body": "",
        "user": {"login": "outside"},
        "author_association": "MEMBER",
        "state": "DISMISSED",
    }
    assert not state([marker(1, at=T2), evidence(at=T3)], [dismissed])


def test_native_approval_remains_native():
    review = {
        "id": 10,
        "commit_id": OLD,
        "submitted_at": T1,
        "body": "",
        "user": {"login": formal.formal_reviewer()},
        "author_association": "MEMBER",
        "state": "APPROVED",
    }
    found = state([], [review])
    assert found and found["approved"] and found["source"] == "native_review"
    assert found["reviewed_sha"] == OLD


def test_normal_edit_to_lease_status_does_not_erase_completed_source_review():
    assert state(
        [
            marker(1),
            evidence(),
            {**comment(3, "<!-- rotisserie-label-claim-status-v1 -->"), "updated_at": T3},
        ]
    )["approved"]


def test_later_known_contribution_invalidates_review_independence():
    author = policy.agent_model_author_marker(
        pr=PR, head=CURRENT, model="gpt-sol", agent="external-test"
    )
    assert not state([marker(1), evidence(), comment(3, author, T3)])


def test_unknown_model_remains_approved_for_trusted_controller_receipt():
    found = state([marker(1)])
    assert found and found["approved"] and found["model"] is None
    assert found["reviewed_sha"] == OLD


def test_distinct_later_contributor_does_not_reset_review():
    author = policy.agent_model_author_marker(
        pr=PR, head=CURRENT, model="gpt-terra", agent="external-other"
    )
    assert state([marker(1), evidence(), comment(3, author, T3)])["approved"]
