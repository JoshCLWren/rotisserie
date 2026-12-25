"""Recognition and publishing agree on the owner-authorized collision exception."""

from __future__ import annotations

import json

import factory_adopter
import factory_approval_policy as policy
import factory_outside_approval as outside
import factory_review_history as history
import pytest

HEAD = "a" * 40
PRIMARY = "primary-reviewer"
ALT = "owner"
AUTHORIZED_REPO = "owner/widgets"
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


@pytest.fixture
def configure(monkeypatch, tmp_path):
    def configure(repo, primary=PRIMARY, alternate=None, config_repo=None):
        monkeypatch.setenv("GITHUB_REPOSITORY", repo)
        monkeypatch.setenv("FACTORY_FORMAL_REVIEWER", primary)
        owner, name = (config_repo or repo).split("/")
        path = tmp_path / "config.toml"
        text = f'[repository]\nowner = "{owner}"\nname = "{name}"\n'
        if alternate is not None:
            text += f'[identities]\nalternate_reviewer = "{alternate}"\n'
        path.write_text(text)
        monkeypatch.setenv("ROTISSERIE_CONFIG", str(path))
        factory_adopter.load_config.cache_clear()

    yield configure
    factory_adopter.load_config.cache_clear()


@pytest.mark.parametrize("gate", ["exact", "pr"])
@pytest.mark.parametrize(
    ("repo", "primary", "alternate", "author", "who", "state", "approved"),
    [
        (AUTHORIZED_REPO, PRIMARY, None, PRIMARY.upper(), ALT.upper(), "APPROVED", False),
        (AUTHORIZED_REPO, PRIMARY, ALT, PRIMARY.upper(), ALT.upper(), "APPROVED", True),
        (AUTHORIZED_REPO, PRIMARY, "other", PRIMARY, "other", "APPROVED", False),
        (AUTHORIZED_REPO, PRIMARY, ALT, PRIMARY, PRIMARY, "APPROVED", False),
        (AUTHORIZED_REPO, PRIMARY, ALT, "unrelated", ALT, "APPROVED", False),
        (AUTHORIZED_REPO, PRIMARY, ALT, "unrelated", PRIMARY, "APPROVED", True),
        (AUTHORIZED_REPO, PRIMARY, None, ALT, ALT, "APPROVED", False),
        (AUTHORIZED_REPO, PRIMARY, None, ALT, PRIMARY, "APPROVED", True),
        ("owner/other", PRIMARY, None, PRIMARY, ALT, "APPROVED", False),
        ("acme/widgets", PRIMARY, ALT, PRIMARY, ALT, "APPROVED", False),
        ("acme/widgets", PRIMARY, "acme", PRIMARY, "acme", "APPROVED", True),
        (AUTHORIZED_REPO, ALT, ALT, ALT, ALT, "APPROVED", False),
        (AUTHORIZED_REPO, PRIMARY, "null", PRIMARY, "null", "APPROVED", False),
        (AUTHORIZED_REPO, PRIMARY, "a,b", PRIMARY, "a,b", "APPROVED", False),
        (AUTHORIZED_REPO, PRIMARY, ALT, None, ALT, "APPROVED", False),
        (AUTHORIZED_REPO, PRIMARY, ALT, "null", ALT, "APPROVED", False),
        (AUTHORIZED_REPO, PRIMARY, ALT, PRIMARY, ALT, "COMMENTED", False),
    ],
)
def test_single_designated_native_identity(
    monkeypatch, configure, gate, repo, primary, alternate, author, who, state, approved
):
    configure(repo, primary, alternate)
    # An ambient variable never authorizes the alternate.
    monkeypatch.setenv(ALT_ENV, repo.split("/")[0])
    rows = [native(who, state, "Verdict: approve")]
    if gate == "exact":
        result = policy.formal_approval(rows, head=HEAD, author_login=author)
        assert (result is not None) == approved
    else:
        result = policy.pr_level_review_state(rows, author_login=author)
        assert bool(result and result["approved"]) == approved


def test_alternate_does_not_erase_veto_or_model_conflict(configure):
    configure(AUTHORIZED_REPO, alternate=ALT)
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


@pytest.mark.parametrize(
    ("target", "approved"),
    [(AUTHORIZED_REPO, True), ("owner/other", False), ("acme/widgets", False)],
)
def test_history_readers_use_target_repository(configure, target, approved):
    configure(AUTHORIZED_REPO, alternate=ALT)
    row = native(ALT)

    def fetch(path):
        if "/reviews?" in path:
            return [row] if path.endswith("page=1") else []
        if "/comments?" in path:
            return []
        return {"user": {"login": PRIMARY}, "state": "open", "head": {"sha": HEAD}}

    def gh(args):
        if "/reviews?" in " ".join(args):
            return json.dumps({**row, "login": ALT})
        return PRIMARY

    result = history.formal_pr_approval(target, 42, fetch)
    assert bool(result and result["approved"]) is approved
    assert history.formal_approved_at_head(target, 42, HEAD, gh=gh) is approved
    source = history.pr_source_review_state(target, 42, fetch)
    assert bool(source and source["approved"]) is approved
    legacy = outside.evaluate(fetch, 42, owner=target.split("/")[0], repo=target)
    assert legacy.approved is approved
    # A legacy caller that cannot prove target identity cannot opt into the owner.
    assert not outside.evaluate(fetch, 42, owner=target.split("/")[0]).approved


def test_opt_in_config_cannot_be_reused_for_other_adopter(configure):
    configure("owner/other", alternate=ALT, config_repo=AUTHORIZED_REPO)
    assert policy.reviewer_for(PRIMARY, repo="owner/other") is None
