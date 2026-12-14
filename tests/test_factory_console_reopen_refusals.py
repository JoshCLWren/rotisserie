"""``baste reopen`` refuses to act on park state it cannot prove."""

from __future__ import annotations

from typing import Any

import pytest
from test_factory_console import (  # type: ignore[import-not-found]
    REPO,
    FakeGitHub,
    fake,
    invoke,
)
from test_factory_console_reopen import (  # type: ignore[import-not-found]
    HEAD,
    OTHER,
    label_puts,
    pull,
    store,
)

from rotisserie.factory_console import runtime
from rotisserie.factory_console.github import GitHubError
from rotisserie.factory_console.service import loops
from rotisserie.factory_console.service import reopen as reopen_service

__all__ = ["fake", "store"]


def test_reopen_refuses_an_open_unparked_pull_request(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(reopen_service, "store_reachable", lambda: True)
    fake.routes[r"pulls/5766$"] = pull(
        state="open", labels=("factory", "factory:review", "factory:unowned")
    )
    fake.routes[r"issues/5766/comments"] = []
    code, out = invoke(["reopen", "pr:5766", "--yes"])
    assert code == 3
    assert "already open and not parked" in out
    assert not any(call[:2] == ["pr", "reopen"] for call in fake.calls)
    assert not any(call[:3] == ["api", "--method", "POST"] for call in fake.calls)


def test_reopen_refuses_an_active_claim(fake: FakeGitHub) -> None:
    fake.routes[r"pulls/5766$"] = pull(labels=("factory:parked", "factory:claimed"))
    code, out = invoke(["reopen", "pr:5766", "--yes"])
    assert code == 3
    assert "held by factory:claimed" in out
    assert not any(call[:2] == ["pr", "reopen"] for call in fake.calls)


def test_direct_reopen_refuses_when_it_cannot_reach_the_store(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(reopen_service, "store_reachable", lambda: False)
    fake.routes[r"pulls/5766$"] = pull(labels=("factory:parked",))
    code, out = invoke(["reopen", "pr:5766", "--yes"])
    assert code == 4
    assert "factory store is not available" in out
    assert "--via github" in out
    assert not any(call[:2] == ["pr", "reopen"] for call in fake.calls)
    assert not label_puts(fake)
    assert not any(call[:3] == ["api", "--method", "POST"] for call in fake.calls)


def test_direct_reopen_refuses_when_the_store_is_unavailable_without_park_evidence(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unknown store state is not "unparked": a closed PR is left alone."""
    monkeypatch.setattr(reopen_service, "store_reachable", lambda: False)
    fake.routes[r"pulls/5766$"] = pull(labels=("factory", "factory:review"))
    fake.routes[r"issues/5766/comments"] = []
    code, out = invoke(["reopen", "pr:5766", "--yes"])
    assert code == 4
    assert "park cannot be verified or released" in out
    assert not any(call[:2] == ["pr", "reopen"] for call in fake.calls)
    assert not label_puts(fake)


def test_reopen_refuses_a_malformed_park_history_page(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A full page followed by an unreadable one is unknown, never "no park"."""
    calls = {"pages": 0}

    def pages() -> Any:
        calls["pages"] += 1
        if calls["pages"] == 1:
            return [{"user": {"login": "someone"}, "body": "noise"}] * loops.PAGE
        return {"message": "Bad credentials"}

    monkeypatch.setattr(reopen_service, "store_reachable", lambda: True)
    fake.routes[r"pulls/5766$"] = pull(labels=("factory", "factory:review"))
    fake.routes[r"issues/5766/comments"] = pages
    code, out = invoke(["reopen", "pr:5766", "--yes"])
    assert code == 4
    assert "park comment history could not be read completely" in out
    assert "malformed" in out
    assert not any(call[:2] == ["pr", "reopen"] for call in fake.calls)
    assert not label_puts(fake)
    assert not any(call[:3] == ["api", "--method", "POST"] for call in fake.calls)


def test_reopen_refuses_a_failed_park_history_fetch(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = {"pages": 0}

    def pages() -> Any:
        calls["pages"] += 1
        if calls["pages"] == 1:
            return [{"user": {"login": "someone"}, "body": "noise"}] * loops.PAGE
        raise GitHubError("history read timed out")

    monkeypatch.setattr(reopen_service, "store_reachable", lambda: True)
    fake.routes[r"pulls/5766$"] = pull(labels=("factory", "factory:review"))
    fake.routes[r"issues/5766/comments"] = pages
    code, out = invoke(["reopen", "pr:5766", "--yes"])
    assert code == 4
    assert "park comment history could not be read completely" in out
    assert "history read timed out" in out
    assert not any(call[:2] == ["pr", "reopen"] for call in fake.calls)
    assert not label_puts(fake)


def test_reopen_proceeds_when_the_store_proves_no_park(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    turso = runtime.module("factory_turso_loops")
    monkeypatch.setattr(
        turso, "park_record", lambda *_args: turso.ParkRecord(frozenset(), True, True)
    )
    monkeypatch.setattr(turso, "release", lambda *_args: False)
    monkeypatch.setattr(reopen_service, "store_reachable", lambda: True)
    fake.routes[r"pulls/5766$"] = pull(labels=("factory", "priority:P1"))
    fake.routes[r"issues/5766/comments"] = []
    code, out = invoke(["reopen", "pr:5766", "--yes"])
    assert code == 0
    assert "Reopened PR #5766" in out
    assert ["pr", "reopen", "5766", "--repo", REPO] in fake.calls
    assert label_puts(fake)
    assert not any(call[:3] == ["api", "--method", "POST"] for call in fake.calls)


def test_reopen_refuses_a_label_park_without_a_head(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A label records no head, so an unreadable head is unknown, never permission."""
    monkeypatch.setattr(reopen_service, "store_reachable", lambda: True)
    fake.routes[r"pulls/5766$"] = pull(head="")
    code, out = invoke(["reopen", "pr:5766", "--yes"])
    assert code == 4
    assert "head is unreadable" in out
    assert not any(call[:2] == ["pr", "reopen"] for call in fake.calls)
    assert not label_puts(fake)


def test_reopen_refuses_a_label_park_the_store_cannot_validate(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No store record of a park or a release: the label's head stays unknown."""
    monkeypatch.setattr(reopen_service, "store_reachable", lambda: True)
    fake.routes[r"pulls/5766$"] = pull()
    fake.routes[r"issues/5766/comments"] = []
    code, out = invoke(["reopen", "pr:5766", "--yes"])
    assert code == 4
    assert "absence of head information is not permission" in out
    assert not any(call[:2] == ["pr", "reopen"] for call in fake.calls)
    assert not label_puts(fake)


def test_reopen_refuses_a_label_park_recorded_for_another_head(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    turso = runtime.module("factory_turso_loops")
    monkeypatch.setattr(
        turso, "park_record", lambda *_args: turso.ParkRecord(frozenset({OTHER}), True, False)
    )
    monkeypatch.setattr(reopen_service, "store_reachable", lambda: True)
    fake.routes[r"pulls/5766$"] = pull()
    code, out = invoke(["reopen", "pr:5766", "--yes"])
    assert code == 4
    assert "another head" in out
    assert "cannot be validated" in out
    assert not any(call[:2] == ["pr", "reopen"] for call in fake.calls)
    assert not label_puts(fake)


def test_reopen_proceeds_when_the_store_explicitly_released_a_label_park(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The one override of a headless label park is a store record that says it ended."""
    turso = runtime.module("factory_turso_loops")
    monkeypatch.setattr(
        turso, "park_record", lambda *_args: turso.ParkRecord(frozenset(), True, True)
    )
    monkeypatch.setattr(reopen_service, "store_reachable", lambda: True)
    fake.routes[r"pulls/5766$"] = pull()
    fake.routes[r"issues/5766/comments"] = []
    code, out = invoke(["reopen", "pr:5766", "--yes"])
    assert code == 0
    assert "Reopened PR #5766" in out
    assert ["pr", "reopen", "5766", "--repo", REPO] in fake.calls


def test_reopen_refuses_a_store_park_record_that_is_not_a_record(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    turso = runtime.module("factory_turso_loops")
    monkeypatch.setattr(turso, "park_record", lambda *_args: None)
    monkeypatch.setattr(reopen_service, "store_reachable", lambda: True)
    fake.routes[r"pulls/5766$"] = pull(labels=("factory", "factory:review"))
    code, out = invoke(["reopen", "pr:5766", "--yes"])
    assert code == 4
    assert "instead of a park record" in out
    assert not any(call[:2] == ["pr", "reopen"] for call in fake.calls)
    assert not label_puts(fake)


def test_reopen_refuses_a_non_boolean_store_release(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    turso = runtime.module("factory_turso_loops")
    monkeypatch.setattr(
        turso, "park_record", lambda *_args: turso.ParkRecord(frozenset({HEAD}), True, False)
    )
    monkeypatch.setattr(turso, "release", lambda *_args: None)
    monkeypatch.setattr(reopen_service, "store_reachable", lambda: True)
    fake.routes[r"pulls/5766$"] = pull()
    code, out = invoke(["reopen", "pr:5766", "--yes"])
    assert code == 4
    assert "not a boolean" in out
    assert "NOT reopened" in out
    assert not any(call[:2] == ["pr", "reopen"] for call in fake.calls)
    assert not label_puts(fake)


def test_reopen_refuses_an_issue(fake: FakeGitHub) -> None:
    code, out = invoke(["reopen", "issue:5", "--yes"])
    assert code == 2
    assert "reopen takes pull requests" in out
