"""Approved means auto-merge on; only the two accounts count, never the writer's model."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / ".github" / "scripts"), str(ROOT / "install")]

import factory_auto_merge as auto
import install

REPO = "acme/widgets"


def row(
    user: str = "acme", *, state: str = "COMMENTED", verdict: str = "approve", model: str = "b"
):
    return {"user": {"login": user}, "state": state, "body": f"Model: {model}\nVerdict: {verdict}"}


def decide(rows, writer="a"):
    return auto.approval(rows, owner="acme", reviewer="RotisserieOven", writer=writer)


def test_either_kind_of_approval_counts_and_is_never_taken_back() -> None:
    assert decide([row()]) == "verdict"
    native = row("RotisserieOven", state="APPROVED")
    assert decide([native, row(state="CHANGES_REQUESTED", verdict="changes-requested")]) == "native"
    assert decide([row(), row(verdict="changes-requested")]) == "verdict"


def test_strangers_and_the_writing_model_do_not_approve() -> None:
    assert decide([row("stranger"), row("stranger", state="APPROVED")]) is None
    assert decide([row(model="Sonnet (claude-x-5)")], writer="claude-x-5") is None
    assert decide([row(model="claude-x-5")], writer="") == "verdict"


class Hub:
    def __init__(self, **pull):
        self.pull = {"state": "open", "head": {"sha": "f" * 40}, "user": {"login": "acme"}, **pull}
        self.rows = [row()]
        self.calls: list[tuple[list[str], str]] = []

    def __call__(self, args, *, token=""):
        self.calls.append((args, token))
        path = next((a for a in args if a.startswith("repos/")), "")
        if "--jq" in args:
            return "fix\n\nModel: a\n"
        if "--slurp" in args:
            return json.dumps([self.rows if "/reviews" in path else []])
        if path.endswith("/pulls/7"):
            return json.dumps(self.pull)
        return ""


def test_a_verdict_posts_the_second_approval_and_arms_with_a_person_token() -> None:
    hub = Hub()
    env = {"FACTORY_REVIEWER_TOKEN": "second", "PR_REBASE_TOKEN": "owner"}
    assert auto.arm(REPO, 7, gh=hub, env=env) == "armed"
    posted, merged = hub.calls[-2:]
    assert "event=APPROVE" in posted[0] and posted[1] == "second"
    assert merged == (["pr", "merge", "7", "--repo", REPO, "--auto", "--squash"], "owner")


def test_drafts_and_unapproved_pull_requests_are_left_alone() -> None:
    draft, bare = Hub(draft=True), Hub()
    bare.rows = []
    assert auto.arm(REPO, 7, gh=draft, env={}) == "not open and ready"
    assert auto.arm(REPO, 7, gh=bare, env={}) == "not approved"
    assert not any(call[0][:2] == ["pr", "merge"] for call in draft.calls + bare.calls)


def test_install_refuses_a_repository_without_a_required_check(tmp_path: Path) -> None:
    writes: list[tuple[str, ...]] = []

    def gh(_target, *args, body=None):
        if args[0] == "repo":
            return json.dumps({"nameWithOwner": REPO, "defaultBranchRef": {"name": "main"}})
        if "/rules/" in args[1]:
            return "[]"
        writes.append(args)
        return ""

    with pytest.raises(install.InstallError, match="requires no CI check"):
        install.configure(tmp_path, check=None, gh=gh)
    assert not writes
    assert install.configure(tmp_path, check="CI", gh=gh).endswith("CI required")
    assert len(writes) == 2
