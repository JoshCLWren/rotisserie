"""The ready sweep projects durable native approval without authorizing a merge."""

from __future__ import annotations

import json
from collections import Counter

import factory_adopter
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
    commits=1,
    repo=REPO,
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
                "commits": commits,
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

    result = outside.promote(repo, PR, fetch=read)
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
        ("producer", "work\n\nModel: chatgpt/gpt-6.2-sol", "work"),
        ("producer", "work", "work\n\nModel: chatgpt/gpt-6.2-sol"),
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


@pytest.mark.parametrize("author", ["other/gpt-6.2-sol", "gpt-6.2-sol"])
def test_distinct_or_unknown_provider_does_not_block_native_approval(monkeypatch, author):
    result, writes, _, _ = promote(
        monkeypatch,
        reviews=[formal(body="Model: chatgpt/gpt-6.2-sol")],
        commit_message=f"work\n\nModel: {author}",
    )
    assert result["promoted"], result
    assert result["provider"] == "chatgpt" and result["model"] == "gpt-6.2-sol"
    assert writes


@pytest.mark.parametrize("marker", [False, True])
def test_later_trusted_rejection_of_old_head_survives_maintenance(monkeypatch, marker):
    if marker:
        body = (
            f"<!-- {outside.policy.MARKER_PREFIX}-factory-semantic-review-v1:"
            f"pr-{PR}:head-{OLD}:reviewer-123:producer-456:verdict-repair -->"
        )
        user = {"login": "github-actions[bot]", "type": "Bot"}
    else:
        body = f"Reviewed head `{OLD}`.\n\nModel: gpt-6.1-terra\n\nVerdict: changes-requested"
        user = {"login": "acme", "type": "User"}
    comment = {
        "user": user,
        "author_association": "OWNER",
        "created_at": "2026-11-25T19:00:00Z",
        "body": body,
    }
    result, writes, _, _ = promote(monkeypatch, reviews=[formal()], comments=[comment])
    assert not result["promoted"] and "requested" in result["reason"]
    assert not writes
    newer = formal(commit=HEAD, ident=11, stamp="2026-11-25T20:00:00Z")
    result, writes, _, _ = promote(monkeypatch, reviews=[formal(), newer], comments=[comment])
    assert result["promoted"], result
    assert writes


def test_unknown_reviewer_does_not_excuse_incomplete_commit_history(monkeypatch):
    result, writes, _, _ = promote(monkeypatch, reviews=[formal()], commits=2)
    assert not result["promoted"] and "history incomplete" in result["reason"]
    assert not writes


def test_untrusted_old_head_rejection_does_not_veto(monkeypatch):
    rejection = formal(
        "CHANGES_REQUESTED", ident=10, login="outsider", stamp="2026-11-25T19:00:00Z"
    )
    rejection["author_association"] = "NONE"
    result, writes, _, _ = promote(monkeypatch, reviews=[formal(), rejection])
    assert result["promoted"], result
    assert writes


@pytest.fixture
def alternate_opt_in(monkeypatch, tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(
        '[repository]\nowner = "acme"\nname = "widgets"\n'
        '[identities]\nalternate_reviewer = "acme"\n'
    )
    monkeypatch.setenv("ROTISSERIE_CONFIG", str(path))
    monkeypatch.setenv("GITHUB_REPOSITORY", REPO)
    monkeypatch.setattr(outside, "_diff", lambda _repo: lambda _pr: "")
    factory_adopter.load_config.cache_clear()
    yield path
    factory_adopter.load_config.cache_clear()


def test_alternate_native_approval_survives_maintenance(monkeypatch, alternate_opt_in):
    result, writes, _, read = promote(
        monkeypatch, pr_author=REVIEWER, reviews=[formal(login="acme")]
    )
    assert result["promoted"], result
    assert result["reviewed_sha"] == OLD and result["head"] == HEAD
    assert result["login"] == "acme" and len(writes) == 1
    assert outside.authorization(REPO, PR, head=HEAD, fetch=read, store=False) is None


def test_cli_check_passes_actual_target_to_alternate_selector(
    monkeypatch, alternate_opt_in, capsys
):
    _, _, _, read = promote(
        monkeypatch, pr_author=REVIEWER, reviews=[formal(login="acme", commit=HEAD)]
    )
    monkeypatch.setattr(outside, "_fetch", lambda _repo: read)
    assert outside.main(["check", "--repo", REPO, "--pr", str(PR)]) == 0
    assert json.loads(capsys.readouterr().out)["approved"]
    assert outside.main(["check", "--repo", "acme/other", "--pr", str(PR)]) == 0
    assert not json.loads(capsys.readouterr().out)["approved"]


def test_alternate_native_approval_respects_later_veto(monkeypatch, alternate_opt_in):
    rejection = formal(
        "CHANGES_REQUESTED", ident=10, login="maintainer", stamp="2026-11-25T19:00:00Z"
    )
    result, writes, _, _ = promote(
        monkeypatch,
        pr_author=REVIEWER,
        reviews=[formal(login="acme"), rejection],
        comments=[legacy_comment()],
    )
    assert not result["promoted"] and "rejected" in result["reason"]
    assert not writes


@pytest.mark.parametrize(
    ("current", "original"),
    [
        ("work\n\nModel: chatgpt/gpt-6.2-sol", "work"),
        ("work", "work\n\nModel: chatgpt/gpt-6.2-sol"),
    ],
)
def test_alternate_native_self_review_stays_blocked(
    monkeypatch, alternate_opt_in, current, original
):
    result, writes, _, _ = promote(
        monkeypatch,
        pr_author=REVIEWER,
        reviews=[formal(login="acme", body="Model: chatgpt/gpt-6.2-sol")],
        commit_message=current,
        original=original,
    )
    assert not result["promoted"] and "authored" in result["reason"]
    assert not writes


def test_alternate_promotion_does_not_reuse_opt_in_for_foreign_target(
    monkeypatch, alternate_opt_in
):
    result, writes, _, _ = promote(
        monkeypatch, pr_author=REVIEWER, reviews=[formal(login="acme")], repo="acme/other"
    )
    assert not result["promoted"] and not writes


def test_unconfigured_primary_self_review_keeps_legacy_fallback_blocked(
    monkeypatch, alternate_opt_in
):
    alternate_opt_in.write_text('[repository]\nowner = "acme"\nname = "widgets"\n')
    factory_adopter.load_config.cache_clear()
    result, writes, _, _ = promote(
        monkeypatch, pr_author=REVIEWER, reviews=[formal()], comments=[legacy_comment()]
    )
    assert not result["promoted"] and not writes
