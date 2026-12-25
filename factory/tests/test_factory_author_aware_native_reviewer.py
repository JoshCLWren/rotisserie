"""Recognition and publishing agree on the owner-authorized collision exception."""

from __future__ import annotations

import json

import factory_approval_policy as policy
import factory_review_history as history
import pytest

HEAD = "a" * 40
PRIMARY = "RotisserieOven"
ALT = "JoshCLWren"
AUTHORIZED_REPO = "JoshCLWren/comic-pile"
ALT_ENV = "FACTORY_ALTERNATE_FORMAL_REVIEWER"


def native(login, state="APPROVED", body=""):
    return {
        "id": 9,
        "user": {"login": login},
        "commit_id": HEAD,
        "state": state,
        "submitted_at": "2026-12-24T00:00:00Z",
        "body": body,
    }


@pytest.mark.parametrize("gate", ["exact", "pr"])
@pytest.mark.parametrize(
    ("repo", "primary", "alternate", "author", "who", "state", "approved"),
    [
        (AUTHORIZED_REPO, PRIMARY, None, PRIMARY.upper(), ALT.upper(), "APPROVED", True),
        (AUTHORIZED_REPO, PRIMARY, ALT, PRIMARY, ALT, "APPROVED", True),
        (AUTHORIZED_REPO, PRIMARY, "other", PRIMARY, "other", "APPROVED", False),
        (AUTHORIZED_REPO, PRIMARY, None, PRIMARY, PRIMARY, "APPROVED", False),
        (AUTHORIZED_REPO, PRIMARY, ALT, "unrelated", ALT, "APPROVED", False),
        (AUTHORIZED_REPO, PRIMARY, ALT, "unrelated", PRIMARY, "APPROVED", True),
        (AUTHORIZED_REPO, PRIMARY, None, ALT, ALT, "APPROVED", False),
        (AUTHORIZED_REPO, PRIMARY, None, ALT, PRIMARY, "APPROVED", True),
        ("JoshCLWren/other", PRIMARY, None, PRIMARY, ALT, "APPROVED", False),
        ("JoshCLWren/other", PRIMARY, ALT, PRIMARY, ALT, "APPROVED", False),
        ("acme/widgets", PRIMARY, "acme", PRIMARY, "acme", "APPROVED", False),
        (AUTHORIZED_REPO, "other-primary", None, "other-primary", ALT, "APPROVED", False),
        (AUTHORIZED_REPO, PRIMARY, None, None, ALT, "APPROVED", False),
        (AUTHORIZED_REPO, PRIMARY, None, "null", ALT, "APPROVED", False),
        (AUTHORIZED_REPO, PRIMARY, ALT, PRIMARY, ALT, "COMMENTED", False),
    ],
)
def test_single_designated_native_identity(
    monkeypatch, gate, repo, primary, alternate, author, who, state, approved
):
    monkeypatch.setenv("GITHUB_REPOSITORY", repo)
    monkeypatch.setenv("FACTORY_FORMAL_REVIEWER", primary)
    if alternate is not None:
        monkeypatch.setenv(ALT_ENV, alternate)
    else:
        monkeypatch.delenv(ALT_ENV, raising=False)
    rows = [native(who, state, "Verdict: approve")]
    if gate == "exact":
        result = policy.formal_approval(rows, head=HEAD, author_login=author)
        assert (result is not None) == approved
    else:
        result = policy.pr_level_review_state(rows, author_login=author)
        assert bool(result and result["approved"]) == approved


def test_alternate_does_not_erase_veto_or_model_conflict(monkeypatch):
    monkeypatch.setenv("GITHUB_REPOSITORY", AUTHORIZED_REPO)
    monkeypatch.setenv("FACTORY_FORMAL_REVIEWER", PRIMARY)
    monkeypatch.delenv(ALT_ENV, raising=False)
    approval = native(ALT, body="Model: example/model-a")
    assert (
        policy.pr_level_review_state(
            [approval], author_login=PRIMARY, contributor_models=["example/model-a"]
        )
        is None
    )
    reject = dict(
        native("maintainer", "CHANGES_REQUESTED"),
        id=10,
        author_association="OWNER",
        commit_id="b" * 40,
    )
    result = policy.pr_level_review_state([approval, reject], author_login=PRIMARY)
    assert result and result["status"] == "changes_requested"


@pytest.mark.parametrize(("target", "approved"), [(AUTHORIZED_REPO, True), ("acme/widgets", False)])
def test_history_readers_use_target_repository(monkeypatch, target, approved):
    # The ambient adopter is not proof that this target permits the alternate.
    monkeypatch.setenv("GITHUB_REPOSITORY", "JoshCLWren/other")
    monkeypatch.setenv("FACTORY_FORMAL_REVIEWER", PRIMARY)
    row = native(ALT)

    def fetch(path):
        if "/reviews?" in path:
            return [row] if path.endswith("page=1") else []
        return {"user": {"login": PRIMARY}}

    def gh(args):
        if "/reviews?" in " ".join(args):
            return json.dumps({**row, "login": ALT})
        return PRIMARY

    result = history.formal_pr_approval(target, 42, fetch)
    assert bool(result and result["approved"]) is approved
    assert history.formal_approved_at_head(target, 42, HEAD, gh=gh) is approved
