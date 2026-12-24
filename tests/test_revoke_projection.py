"""A revoked named claim must stop looking claimed without touching a successor."""

from __future__ import annotations

import json
from typing import Any, cast
from urllib.parse import unquote

import pytest

from rotisserie.factory_console.github import GitHub
from rotisserie.factory_console.service import external, labelclaims
from rotisserie.factory_console.service.claim_status import STATUS_MARKER

REPO = "acme/widgets"
TOKEN = "11111111-1111-4111-8111-111111111111"
OPERATION = "22222222-2222-4222-8222-222222222222"


class Ledger:
    def __init__(self, occupied: bool = False, conflict: bool = False) -> None:
        self.occupied = occupied
        self.conflict = conflict
        self.operation = False

    def revoke_external(
        self, repo: str, operator: str, claim_id: str, *, reason: str
    ) -> dict[str, object]:
        assert (repo, operator, claim_id) == (REPO, "owner", TOKEN)
        if self.conflict:
            return {"status": "conflict"}
        return {
            "status": "revoked",
            "claim_id": TOKEN,
            "client": "agent.alpha",
            "actor": "alice",
            "targets": [7],
        }

    def acquire_operation_lease(self, repo: str, holder: str, number: int) -> str | None:
        assert (repo, number) == (REPO, 7)
        if self.occupied:
            return None
        self.operation = True
        return OPERATION

    def target_lease(self, repo: str, number: int) -> dict[str, object] | None:
        assert (repo, number) == (REPO, 7)
        return {"claim_id": OPERATION} if self.operation else None

    def release_operation_lease(self, repo: str, number: int, token: str, reason: str) -> bool:
        assert (repo, number, token) == (REPO, 7, OPERATION)
        self.operation = False
        return True


class Fixture:
    repo = REPO

    def __init__(self, *, newer_status: bool = False, no_status: bool = False) -> None:
        self.names = ["factory", "factory:unowned", "agent:alpha", "custom"]
        self.status = (
            f"{STATUS_MARKER}\nClaim: `{'newer' if newer_status else TOKEN}`, expires tomorrow."
        )
        self.no_status = no_status
        self.writes: list[str] = []

    def repo_api(self, route: str) -> Any:
        assert route == "issues/7"
        return {"state": "open", "labels": [{"name": name} for name in self.names]}

    def gh(self, *args: str, **kwargs: Any) -> str:
        if args[:3] == ("api", "--paginate", "--slurp"):
            assert args[3] == f"repos/{REPO}/issues/7/comments?per_page=100"
            return json.dumps(
                [[]]
                if self.no_status
                else [[{"id": 88, "author_association": "OWNER", "body": self.status}]]
            )
        if args[2:4] == ("--method", "DELETE"):
            name = unquote(args[1].rsplit("/", 1)[1])
            self.names.remove(name)
            self.writes.append(f"remove:{name}")
        elif args[2:4] == ("--method", "POST"):
            assert args[1] == f"repos/{REPO}/issues/7/labels"
            assert args[-1] == "labels[]=agent:alpha"
            self.names.append("agent:alpha")
            self.writes.append("restore:agent:alpha")
        elif args[2:4] == ("--method", "PATCH"):
            assert args[1] == f"repos/{REPO}/issues/comments/88"
            self.status = args[-1].removeprefix("body=")
            self.writes.append("status")
        else:
            raise AssertionError(args)
        return "{}"


@pytest.mark.parametrize("occupied, conflict", [(False, False), (True, False), (False, True)])
def test_operator_revoke_projects_only_under_a_free_target_fence(
    monkeypatch: pytest.MonkeyPatch, occupied: bool, conflict: bool
) -> None:
    store = Ledger(occupied, conflict)
    github = Fixture()
    monkeypatch.setattr(external, "principal", lambda *_: "owner")
    monkeypatch.setattr(external, "ledger", lambda: cast(Any, store))
    result = external.revoke(cast(GitHub, github), claim_id=TOKEN, reason="stale", environment={})
    assert not store.operation
    if occupied or conflict:
        assert not github.writes
        assert "agent:alpha" in github.names
        assert TOKEN in github.status
    else:
        assert result["status"] == "revoked"
        assert github.names == ["factory", "factory:unowned", "custom"]
        assert github.writes == ["remove:agent:alpha", "status"]
        assert "revoked" in github.status and "free" in github.status


def test_revoke_projection_does_not_overwrite_another_status_receipt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = Ledger()
    github = Fixture(newer_status=True)
    monkeypatch.setattr(external, "principal", lambda *_: "owner")
    monkeypatch.setattr(external, "ledger", lambda: cast(Any, store))
    result = external.revoke(cast(GitHub, github), claim_id=TOKEN, reason="stale", environment={})
    assert result["projection"] == [
        {"number": 7, "status": "deferred", "reason": "status does not identify revoked claim"}
    ]
    assert github.writes == ["remove:agent:alpha"]
    assert "newer" in github.status
    assert not store.operation


def test_interrupted_projection_can_retry_without_holding_a_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = Ledger()
    github = Fixture()
    monkeypatch.setattr(external, "principal", lambda *_: "owner")
    monkeypatch.setattr(external, "ledger", lambda: cast(Any, store))
    original = github.gh
    fail = True

    def interrupted(*args: str, **kwargs: Any) -> str:
        nonlocal fail
        if fail and "PATCH" in args:
            fail = False
            raise RuntimeError("simulated lost status edit")
        return original(*args, **kwargs)

    monkeypatch.setattr(github, "gh", interrupted)
    first = external.revoke(cast(GitHub, github), claim_id=TOKEN, reason="stale", environment={})
    assert first["projection"] == [
        {"number": 7, "status": "deferred", "reason": "projection failed (RuntimeError)"}
    ]
    assert not store.operation
    assert "agent:alpha" not in github.names
    assert TOKEN in github.status
    second = external.revoke(cast(GitHub, github), claim_id=TOKEN, reason="retry", environment={})
    assert second["projection"] == [{"number": 7, "status": "projected"}]
    assert github.writes == ["remove:agent:alpha", "status"]
    assert not store.operation


def test_wrong_actor_removal_then_revoke_replaces_exact_restored_receipt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    github = Fixture()
    github.names.remove("agent:alpha")
    monkeypatch.setattr(
        labelclaims,
        "_holder",
        lambda *_: {
            "claim_id": TOKEN,
            "client": "agent.alpha",
            "actor": "alice",
            "expires_at": "tomorrow",
        },
    )
    restored = labelclaims.finish(
        cast(GitHub, github), "issue", 7, {"GITHUB_ACTOR": "mallory"}, "agent:alpha"
    )
    assert restored["status"] == "restored"
    assert f"Claim: `{TOKEN}`, expires tomorrow." in github.status
    assert "agent:alpha" in github.names

    store = Ledger()
    monkeypatch.setattr(external, "principal", lambda *_: "owner")
    monkeypatch.setattr(external, "ledger", lambda: cast(Any, store))
    revoked = external.revoke(cast(GitHub, github), claim_id=TOKEN, reason="stale", environment={})
    assert revoked["projection"] == [{"number": 7, "status": "projected"}]
    assert "revoked by operator" in github.status
    assert github.writes == ["restore:agent:alpha", "status", "remove:agent:alpha", "status"]
    again = external.revoke(cast(GitHub, github), claim_id=TOKEN, reason="retry", environment={})
    assert again["projection"] == [{"number": 7, "status": "projected"}]
    assert github.writes == ["restore:agent:alpha", "status", "remove:agent:alpha", "status"]


@pytest.mark.parametrize("no_status", [False, True])
def test_status_receipt_absent_or_unattributed_is_reported_truthfully(
    monkeypatch: pytest.MonkeyPatch,
    no_status: bool,
) -> None:
    github = Fixture(no_status=no_status)
    github.status = f"{STATUS_MARKER}\nPreviously restored claim without an identifier."
    store = Ledger()
    monkeypatch.setattr(external, "principal", lambda *_: "owner")
    monkeypatch.setattr(external, "ledger", lambda: cast(Any, store))
    result = external.revoke(cast(GitHub, github), claim_id=TOKEN, reason="stale", environment={})
    expected = (
        {"number": 7, "status": "projected"}
        if no_status
        else {
            "number": 7,
            "status": "deferred",
            "reason": "status does not identify revoked claim",
        }
    )
    assert result["projection"] == [expected]
    assert github.writes == ["remove:agent:alpha"]
    assert "without an identifier" in github.status


@pytest.mark.parametrize("unreadable", ["bad JSON", "{}"])
def test_unreadable_status_is_not_a_successful_noop(
    monkeypatch: pytest.MonkeyPatch,
    unreadable: str,
) -> None:
    store = Ledger()
    github = Fixture()
    original = github.gh

    def gh(*args: str, **kwargs: Any) -> str:
        return (
            unreadable
            if args[:3] == ("api", "--paginate", "--slurp")
            else original(*args, **kwargs)
        )

    monkeypatch.setattr(github, "gh", gh)
    monkeypatch.setattr(external, "principal", lambda *_: "owner")
    monkeypatch.setattr(external, "ledger", lambda: cast(Any, store))
    result = external.revoke(cast(GitHub, github), claim_id=TOKEN, reason="stale", environment={})
    assert result["projection"] == [
        {"number": 7, "status": "deferred", "reason": "projection failed (RuntimeError)"}
    ]
    assert github.writes == ["remove:agent:alpha"]
    assert not store.operation
