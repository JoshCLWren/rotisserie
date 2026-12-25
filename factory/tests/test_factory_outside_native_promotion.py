"""The ready sweep projects durable native approval without authorizing a merge."""

from __future__ import annotations

from collections import Counter

import factory_outside_approval as outside
import pytest

REPO = "acme/widgets"
PR = 42
HEAD = "a" * 40
OLD = "b" * 40
REVIEWER = "RotisserieOven"
APPROVAL_TIME = "2026-11-25T18:00:00Z"


def formal(state="APPROVED", *, commit=OLD, login=REVIEWER, stamp=APPROVAL_TIME, ident=9, body=""):
    return {
        "user": {"login": login},
        "state": state,
        "commit_id": commit,
        "body": body,
        "html_url": f"https://github.com/{REPO}/pull/{PR}#pullrequestreview-{ident}",
        "submitted_at": stamp,
        "id": ident,
        "author_association": "MEMBER",
    }


def promote(
    monkeypatch,
    *,
    reviews=None,
    comments=None,
    original="work",
    pr_author="producer",
    commit_message="work",
):
    calls = Counter()
    writes = []
    monkeypatch.setenv("FACTORY_FORMAL_REVIEWER", REVIEWER)
    monkeypatch.setattr(
        outside.subprocess,
        "run",
        lambda *args, **kw: writes.append((args, kw)) or outside.subprocess.CompletedProcess([], 0),
    )

    def read(path):
        calls[path] += 1
        if path == f"issues/{PR}":
            return {
                "labels": [{"name": x} for x in ("factory", "factory:review", "factory:unowned")]
            }
        if path == f"pulls/{PR}":
            return {
                "state": "open",
                "head": {"sha": HEAD},
                "commits": 1,
                "base": {"ref": "main"},
                "user": {"login": pr_author},
            }
        if path == f"commits/{OLD}":
            return {"sha": OLD, "commit": {"message": original}}
        return {
            f"pulls/{PR}/reviews": reviews or [],
            f"issues/{PR}/comments": comments or [],
            f"pulls/{PR}/commits": [{"sha": HEAD, "commit": {"message": commit_message}}],
        }.get(path.split("?", 1)[0])

    result = outside.promote(REPO, PR, fetch=read)
    return result, writes, calls, read


def legacy_comment():
    return {
        "user": {"login": "acme", "type": "User"},
        "author_association": "OWNER",
        "created_at": "2026-11-25T20:00:00Z",
        "body": f"Reviewed head `{HEAD}`.\n\nModel: gpt-6.1-terra\n\nVerdict: approve",
    }


def test_native_approval_survives_maintenance_without_patch_match_or_new_merge_authority(
    monkeypatch,
):
    result, writes, calls, read = promote(monkeypatch, reviews=[formal()])
    assert result["promoted"], result
    assert result["head"] == HEAD and result["reviewed_sha"] == OLD and result["review_id"] == 9
    assert len(writes) == 1 and '"factory:ready"' in writes[0][1]["input"]
    assert all(count == 1 for count in calls.values())
    monkeypatch.setattr(outside, "_diff", lambda _repo: lambda _pr: "")
    assert outside.authorization(REPO, PR, head=HEAD, fetch=read, store=False) is None


def test_later_trusted_rejection_blocks_promotion_and_does_not_fall_back_to_comment(monkeypatch):
    rejection = formal(
        "CHANGES_REQUESTED", ident=10, login="maintainer", stamp="2026-11-25T19:00:00Z"
    )
    result, writes, _, _ = promote(
        monkeypatch, reviews=[formal(), rejection], comments=[legacy_comment()]
    )
    assert not result["promoted"] and "rejected" in result["reason"]
    assert not writes


def test_newer_native_approval_on_same_timestamp_restores_promotion(monkeypatch):
    rejection = formal("CHANGES_REQUESTED", commit=HEAD, ident=8, login="maintainer")
    result, writes, _, _ = promote(monkeypatch, reviews=[rejection, formal(commit=HEAD)])
    assert result["promoted"], result
    assert writes


@pytest.mark.parametrize(
    ("pr_author", "current", "original"),
    [
        (REVIEWER, "work", "work"),
        ("producer", "work\n\nModel: gpt-6.2-sol", "work"),
        ("producer", "work", "work\n\nModel: gpt-6.2-sol"),
    ],
)
def test_known_native_self_review_does_not_promote(monkeypatch, pr_author, current, original):
    result, writes, _, _ = promote(
        monkeypatch,
        reviews=[formal(body="Model: chatgpt/gpt-6.2-sol")],
        pr_author=pr_author,
        commit_message=current,
        original=original,
    )
    assert not result["promoted"] and not writes


def test_malformed_native_history_does_not_fall_back_to_comment(monkeypatch):
    result, writes, _, _ = promote(
        monkeypatch, reviews=[formal(), formal("DISMISSED")], comments=[legacy_comment()]
    )
    assert not result["promoted"] and "unproven" in result["reason"]
    assert not writes
