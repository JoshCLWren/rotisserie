"""The formal native reviewer is selected by trusted configuration, never by PR data."""

from __future__ import annotations

import factory_approval_policy as policy
import pytest

HEAD = "a" * 40
PRIMARY = "primary-reviewer"
ALT = "standby-reviewer"
ALT_ENV = "FACTORY_ALTERNATE_FORMAL_REVIEWER"


def native(login, state="APPROVED", body=""):
    return {
        "id": 9, "user": {"login": login}, "commit_id": HEAD, "state": state,
        "submitted_at": "2026-12-24T00:00:00Z", "body": body,
    }


@pytest.mark.parametrize("gate", ["exact", "pr"])
@pytest.mark.parametrize(
    ("alternate", "author", "who", "state", "approved"),
    [
        (None, PRIMARY, ALT, "APPROVED", False),
        (ALT, PRIMARY.upper(), ALT.upper(), "APPROVED", True),
        (ALT, PRIMARY, PRIMARY, "APPROVED", False),
        (ALT, "unrelated", ALT, "APPROVED", False),
        (ALT, "unrelated", PRIMARY, "APPROVED", True),
        (ALT, ALT, ALT, "APPROVED", False),
        (ALT, ALT, PRIMARY, "APPROVED", True),
        (PRIMARY.upper(), PRIMARY, PRIMARY, "APPROVED", False),
        ("", PRIMARY, ALT, "APPROVED", False),
        ("K", PRIMARY, "k", "APPROVED", False),
        ("alt--account", PRIMARY, "alt--account", "APPROVED", False),
        ("a,b", PRIMARY, "a,b", "APPROVED", False),
        ("null", PRIMARY, "null", "APPROVED", False),
        (ALT, None, ALT, "APPROVED", False),
        (ALT, "null", ALT, "APPROVED", False),
        (ALT, PRIMARY, ALT, "COMMENTED", False),
    ],
)
def test_single_designated_native_identity(
    monkeypatch, gate, alternate, author, who, state, approved
):
    monkeypatch.setenv("FACTORY_FORMAL_REVIEWER", PRIMARY)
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
    monkeypatch.setenv("FACTORY_FORMAL_REVIEWER", PRIMARY)
    monkeypatch.setenv(ALT_ENV, ALT)
    approval = native(ALT, body="Model: example/model-a")
    assert policy.pr_level_review_state(
        [approval], author_login=PRIMARY, contributor_models=["example/model-a"]
    ) is None
    reject = dict(native("maintainer", "CHANGES_REQUESTED"), id=10, author_association="OWNER")
    result = policy.pr_level_review_state([approval, reject], author_login=PRIMARY)
    assert result and result["status"] == "changes_requested"
