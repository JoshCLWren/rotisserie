"""``baste reopen`` undoes a factory closure; ``baste parks`` shows what is benched."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from test_factory_console import (  # type: ignore[import-not-found]
    REPO,
    FakeGitHub,
    fake,
    invoke,
)

from rotisserie.factory_console import runtime
from rotisserie.factory_console.github import GitHubError
from rotisserie.factory_console.service import loops
from rotisserie.factory_console.service import reopen as reopen_service

__all__ = ["fake"]

HEAD = "d" * 40
OTHER = "e" * 40
TITLE = "Normalize the API key at one credential boundary"


def marker_comment(kind: str, *, head: str = HEAD, pr: int = 5766) -> dict[str, Any]:
    rules = runtime.module("factory_self_heal_rules")
    body = rules.comment_body(
        kind=kind, pr=pr, head=head, ref=f"review-{head[:12]}", text="Parked it."
    )
    return {"user": {"login": "github-actions[bot]", "type": "Bot"}, "body": body}


def pull(
    *,
    state: str = "closed",
    labels: tuple[str, ...] = ("factory:parked", "factory:1234", "agent:bob", "priority:P1"),
    head: str = HEAD,
) -> dict[str, Any]:
    return {
        "number": 5766,
        "title": TITLE,
        "html_url": f"https://github.com/{REPO}/pull/5766",
        "state": state,
        "head": {"sha": head, "ref": "factory/work"},
        "labels": [{"name": name} for name in labels],
    }


@pytest.fixture(autouse=True)
def store(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Never touch a real store: default to "no record" and "no park to release"."""
    turso = runtime.module("factory_turso_loops")
    monkeypatch.setattr(
        turso, "park_record", lambda *_args: turso.ParkRecord(frozenset(), False, False)
    )
    monkeypatch.setattr(turso, "release", lambda *_args: False)
    return turso


def release_called(monkeypatch: pytest.MonkeyPatch) -> list[tuple[object, ...]]:
    calls: list[tuple[object, ...]] = []
    turso = runtime.module("factory_turso_loops")

    def release(repo: str, number: int, head: str, ref: str) -> bool:
        calls.append((repo, number, head, ref))
        return True

    monkeypatch.setattr(turso, "release", release)
    return calls


def label_puts(fake: FakeGitHub) -> list[list[str]]:
    return [
        call
        for call in fake.calls
        if call[:3] == ["api", "--method", "PUT"] and call[3].endswith("/labels")
    ]


def put_labels(call: list[str]) -> set[str]:
    return {
        call[index + 1].removeprefix("labels[]=") for index, item in enumerate(call) if item == "-f"
    }


def posted_comment(fake: FakeGitHub, number: int = 5766) -> str:
    for call in fake.calls:
        path = next((item for item in call if f"issues/{number}/comments" in item), "")
        if call[:3] == ["api", "--method", "POST"] and path and "body=" in " ".join(call):
            body = next(item for item in call if item.startswith("body="))
            return str(body).removeprefix("body=")
    raise AssertionError("no comment was posted")


def test_reopen_releases_the_park_and_reages_the_item(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = release_called(monkeypatch)
    turso = runtime.module("factory_turso_loops")
    monkeypatch.setattr(
        turso, "park_record", lambda *_args: turso.ParkRecord(frozenset({HEAD}), True, False)
    )
    monkeypatch.setattr(reopen_service, "store_reachable", lambda: True)
    fake.routes[r"pulls/5766$"] = pull()
    code, out = invoke(["reopen", "pr:5766", "--yes"])
    assert code == 0
    assert "Reopened PR #5766" in out
    assert "reset attempts" in out
    assert calls and calls[0][1:3] == (5766, HEAD)
    assert ["pr", "reopen", "5766", "--repo", REPO] in fake.calls
    rules = runtime.module("factory_self_heal_rules")
    marker = rules.parse_marker(posted_comment(fake).splitlines()[0])
    assert marker is not None and marker["kind"] == "loop-released" and marker["head"] == HEAD
    puts = label_puts(fake)
    assert len(puts) == 1
    assert put_labels(puts[0]) == {
        "factory",
        "factory:review",
        "factory:unowned",
        "priority:P1",
    }
    # One atomic replacement removes the stale claim in the same request.
    assert not any(
        call[:3] == ["api", "--method", "DELETE"] and "/labels/" in call[3] for call in fake.calls
    )
    assert not any(
        call[:3] == ["api", "--method", "POST"] and call[3].endswith("/labels")
        for call in fake.calls
    )
    # The park is released and the labels are fixed before the PR is reopened.
    comment_at = next(
        index
        for index, call in enumerate(fake.calls)
        if call[:3] == ["api", "--method", "POST"] and call[3].endswith("/comments")
    )
    labels_at = fake.calls.index(puts[0])
    reopen_at = fake.calls.index(["pr", "reopen", "5766", "--repo", REPO])
    assert comment_at < labels_at < reopen_at
    # The release supersedes the park comment: the console's own decision now
    # sees no hold at that head.
    assert loops.park_hold([marker_comment("loop-parked")], pr=5766, head=HEAD) is not None
    assert (
        loops.park_hold(
            [marker_comment("loop-parked"), marker_comment("loop-released")],
            pr=5766,
            head=HEAD,
        )
        is None
    )


def test_reopen_does_not_reopen_when_the_store_release_fails(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    turso = runtime.module("factory_turso_loops")
    monkeypatch.setattr(
        turso, "park_record", lambda *_args: turso.ParkRecord(frozenset({HEAD}), True, False)
    )

    def release(repo: str, number: int, head: str, ref: str) -> bool:
        raise RuntimeError("Turso token expired")

    monkeypatch.setattr(turso, "release", release)
    monkeypatch.setattr(reopen_service, "store_reachable", lambda: True)
    fake.routes[r"pulls/5766$"] = pull()
    code, out = invoke(["reopen", "pr:5766", "--yes"])
    assert code == 4
    assert "NOT reopened" in out
    assert "Turso token expired" in out
    assert "Nothing was changed" in out
    assert not any(call[:2] == ["pr", "reopen"] for call in fake.calls)
    assert not any(call[:3] == ["api", "--method", "POST"] for call in fake.calls)
    assert not label_puts(fake)


def test_reopen_does_not_reopen_when_the_label_replacement_fails(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    release_called(monkeypatch)
    turso = runtime.module("factory_turso_loops")
    monkeypatch.setattr(
        turso, "park_record", lambda *_args: turso.ParkRecord(frozenset({HEAD}), True, False)
    )
    monkeypatch.setattr(reopen_service, "store_reachable", lambda: True)
    fake.routes[r"pulls/5766$"] = pull()

    def fail() -> None:
        raise GitHubError("label API down")

    fake.routes[r"issues/5766/labels$"] = fail
    code, out = invoke(["reopen", "pr:5766", "--yes"])
    assert code == 4
    assert "atomic label replacement failed" in out
    assert "label API down" in out
    assert not any(call[:2] == ["pr", "reopen"] for call in fake.calls)


def test_reopen_resets_the_attempts_that_would_park_again() -> None:
    """A release re-ages the loop window: runs before it stop counting."""
    turso = runtime.module("factory_turso_loops")
    item_loop = runtime.module("factory_item_loop")
    rows = [
        {
            "id": 1,
            "created_at": 100,
            "pr": "5766",
            "head": HEAD,
            "stage": "factory:review",
            "kind": "loop-parked",
        },
        {
            "id": 2,
            "created_at": 200,
            "pr": "5766",
            "head": HEAD,
            "stage": "factory:review",
            "kind": "loop-released",
        },
    ]
    park = turso.parks(rows)["pr:5766"]
    assert turso.parked_heads(park) == set()
    released_at = datetime.fromtimestamp(200, UTC)
    failed = [
        item_loop.Run(datetime.fromtimestamp(100 + minute * 10, UTC), "review", "m", "work_failure")
        for minute in range(6)
    ]
    open_items = {"pr:5766": ["factory", "factory:review"]}
    assert (
        item_loop.find(
            {"pr:5766": failed},
            now=datetime.fromtimestamp(150, UTC),
            open_items=open_items,
            parked_at={"pr:5766": datetime.fromtimestamp(90, UTC)},
        )
        != []
    )
    assert (
        item_loop.find(
            {"pr:5766": failed},
            now=datetime.fromtimestamp(250, UTC),
            open_items=open_items,
            parked_at={"pr:5766": released_at},
        )
        == []
    )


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


def test_reopen_via_github_runs_the_trusted_workflow(fake: FakeGitHub) -> None:
    fake.routes[r"actions/runs/900$"] = {"id": 900, "status": "completed", "conclusion": "success"}
    fake.artifacts["rotisserie-label-claim-900"] = {
        "command": "reopen",
        "reopened": [
            {
                "pr": 5766,
                "head": HEAD,
                "park_released": True,
                "labels_after": ["factory", "factory:review", "factory:unowned"],
            }
        ],
        "refused": [],
        "result": "completed",
        "exit_code": 0,
    }
    code, out = invoke(["reopen", "pr:5766", "--yes", "--via", "github"])
    assert code == 0
    assert "Reopened PR #5766" in out
    assert fake.dispatch_inputs() == {"mode": "reopen", "targets": "pr:5766"}


def test_reopen_without_yes_changes_nothing_outside_a_terminal(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    turso = runtime.module("factory_turso_loops")
    monkeypatch.setattr(
        turso, "park_record", lambda *_args: turso.ParkRecord(frozenset({HEAD}), True, False)
    )
    monkeypatch.setattr(reopen_service, "store_reachable", lambda: True)
    fake.routes[r"pulls/5766$"] = pull(labels=("factory:parked",))
    code, out = invoke(["reopen", "pr:5766"])
    assert code == 3
    assert "Add --yes" in out
    assert not any(call[:2] == ["pr", "reopen"] for call in fake.calls)


def test_reopen_refuses_an_issue(fake: FakeGitHub) -> None:
    code, out = invoke(["reopen", "issue:5", "--yes"])
    assert code == 2
    assert "reopen takes pull requests" in out


def test_parks_lists_the_head_and_reason(fake: FakeGitHub) -> None:
    fake.routes[r"pulls\?state=open"] = [
        pull(state="open", labels=("factory", "factory:review", "factory:parked"))
    ]
    fake.routes["search/issues"] = {"items": [{"number": 5766}]}
    fake.routes[r"issues/5766/comments"] = [marker_comment("loop-parked")]
    code, out = invoke(["parks"])
    assert code == 0
    assert "Self-heal parks (1)" in out
    assert "#5766" in out
    assert HEAD[:12] in out
    assert "Parked it." in out


def test_parks_refuses_an_unreadable_park_history(fake: FakeGitHub) -> None:
    fake.routes[r"pulls\?state=open"] = [
        pull(state="open", labels=("factory", "factory:review", "factory:parked"))
    ]
    fake.routes["search/issues"] = {"items": [{"number": 5766}]}
    fake.routes[r"issues/5766/comments"] = {"message": "Bad credentials"}
    code, out = invoke(["parks"])
    assert code == 4
    assert "Could not prove the factory park list" in out
