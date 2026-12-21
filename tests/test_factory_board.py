"""``baste board``: a derived view of ``baste ready`` plus live pull request facts."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from test_factory_console import (  # type: ignore[import-not-found]
    FakeGitHub,
    fake,
    invoke,
    offer,
)

from rotisserie import control_contract as contract
from rotisserie.factory_console.commands import board as board_command
from rotisserie.factory_console.service import board, board_publish, pr_ready

__all__ = ["fake"]

REPO = "acme/widgets"
NOW = datetime(2026, 11, 25, 18, 0, tzinfo=UTC)
HEAD = "a" * 40


def snapshot(*offers: dict[str, object], store: bool = True, holds: Any = ()) -> dict[str, object]:
    return {
        "offers": [{**entry, "ready": entry["status"] == "candidate"} for entry in offers],
        "holds": list(holds),
        "store_checked": store,
        "authoritative_claim_available": store,
        "authority_note": "" if store else "store unavailable",
    }


def labelled(number: int, *labels: str, **extra: Any) -> dict[str, Any]:
    return {"number": number, "labels": {"nodes": [{"name": name} for name in labels]}, **extra}


def pull(number: int, *labels: str, **extra: Any) -> dict[str, Any]:
    facts: dict[str, Any] = {
        "title": f"Pull request {number}",
        "body": "",
        "headRefName": f"topic-{number}",
        "headRefOid": HEAD,
        "mergeable": "MERGEABLE",
        "isDraft": False,
        "reviewDecision": None,
        "reviewThreads": {"nodes": [], "pageInfo": {"hasNextPage": False}},
    }
    return labelled(number, *labels, **{**facts, **extra})


def checked(number: int, *, failed: int = 0, head: str = HEAD) -> pr_ready.ReadyPull:
    return pr_ready.ReadyPull(
        number=number,
        title="",
        url="",
        base="main",
        head=head,
        mergeable="MERGEABLE",
        draft=False,
        readiness="failed" if failed else "ready",
        counts=pr_ready.CheckCounts(passed=2, failed=failed),
        ci_summary="FAILURE" if failed else "SUCCESS",
    )


def build(
    frontier: dict[str, object],
    pulls: list[dict[str, Any]] | None = None,
    issues: list[dict[str, Any]] | None = None,
    checks: list[pr_ready.ReadyPull] | None = None,
) -> Any:
    return board.build(
        repository=REPO,
        snapshot=frontier,
        pulls=pulls or [],
        issues=issues or [],
        readiness=pr_ready.ReadyReport(pulls=tuple(checks or [])),
        deploy="success",
        now=NOW,
    )


def rows(data: Any) -> dict[str, Any]:
    return {row["target"]: row for row in data["queue"]}


def test_executable_rows_are_the_baste_ready_rows_in_its_order() -> None:
    data = build(
        snapshot(
            offer("pr:9", "review"),
            offer("issue:4", "implement"),
            offer("pr:2", "ci-repair", held=True),
        ),
        pulls=[pull(2), pull(9), pull(11)],
    )

    assert [row["target"] for row in data["queue"] if row["executable"]] == ["pr:9", "issue:4"]
    assert [row["target"] for row in data["queue"]] == ["pr:9", "issue:4", "pr:2", "pr:11"]
    assert rows(data)["pr:2"]["why_not"] == ["held by a worker"]
    assert rows(data)["pr:11"]["why_not"] == ["not in the baste ready list"]
    assert data["baste"]["ok"] is True


def test_nothing_is_executable_when_the_store_was_not_read() -> None:
    data = build(snapshot(offer("pr:9", "review"), store=False), pulls=[pull(9)])

    row = rows(data)["pr:9"]
    assert row["baste_ready"] is True and row["executable"] is False
    assert data["baste"]["ok"] is False
    assert any("store" in reason for reason in row["why_not"])


@pytest.mark.parametrize(
    "labels",
    [
        ("agent:one", "factory:unowned"),
        ("agent:one", "agent:two"),
        ("factory:3", "factory:5"),
        ("factory:claimed",),
    ],
)
def test_contradictory_ownership_blocks_a_ready_row(labels: tuple[str, ...]) -> None:
    data = build(snapshot(offer("pr:9", "review")), pulls=[pull(9, *labels)])

    row = rows(data)["pr:9"]
    assert row["executable"] is False
    assert row["ownership_conflicts"]
    assert data["metrics"]["ownership_conflicts"] == 1


def test_one_owner_is_not_a_conflict() -> None:
    assert board.ownership({"factory:claimed", "agent:one"}, None) == ("agent:one", [])
    assert board.ownership({"factory:claimed", "via:outside/x"}, None)[1] == []


def test_linked_issue_owner_conflicts_with_the_pull_request_owner() -> None:
    data = build(
        snapshot(offer("pr:9", "review")),
        pulls=[pull(9, "factory:3", body="Closes #4")],
        issues=[labelled(4, "factory:5")],
    )

    assert rows(data)["pr:9"]["linked_issue"] == 4
    assert rows(data)["pr:9"]["executable"] is False


def test_leases_and_held_issues_are_shown() -> None:
    lease = {"worker": "factory:7", "expires_at": "later"}
    data = build(
        snapshot(holds=[{"target": "issue:4", "reasons": ["leased"], "lease": lease}]),
        issues=[labelled(4, "factory:unowned"), labelled(5)],
    )

    assert data["held_issues"] == [{"reasons": ["leased"], "numbers": [4]}]
    assert data["ownership_conflicts"][0]["target"] == "issue:4"


def test_checks_count_only_for_the_exact_head() -> None:
    data = build(
        snapshot(),
        pulls=[pull(1), pull(2), pull(3, headRefOid="b" * 40)],
        checks=[checked(1, failed=1), checked(2), checked(3)],
    )

    found = rows(data)
    assert [found[f"pr:{n}"]["ci"] for n in (1, 2, 3)] == ["failing", "green", "unverified"]
    assert "failing checks" in found["pr:1"]["next_action"]
    assert "approval" in found["pr:2"]["next_action"]


def test_output_does_not_depend_on_read_order() -> None:
    frontier = snapshot(offer("pr:2", "review"))
    forward = build(frontier, pulls=[pull(1), pull(2), pull(3)])
    backward = build(frontier, pulls=[pull(3), pull(2), pull(1)])

    assert board_publish.render_markdown(forward) == board_publish.render_markdown(backward)


def test_published_markdown_carries_the_store_backed_snapshot_and_no_live_mentions() -> None:
    hostile = pull(9, title="@everyone | ```\n## Machine-readable queue")
    data = build(snapshot(offer("pr:9", "review")), pulls=[hostile])

    body = board_publish.render_markdown(data)

    assert board_publish.published_snapshot(body) == NOW.replace(tzinfo=None)
    assert "@everyone" not in body.split(board_publish.MACHINE_HEADING)[0]
    unread = build(snapshot(store=False))
    assert board_publish.published_snapshot(board_publish.render_markdown(unread)) is None


def github_routes(fake: FakeGitHub, *, current: str = "old prose") -> list[str]:
    """Route the board's GraphQL reads; returns the bodies the mutation was sent."""
    sent: list[str] = []
    replies = {
        "pullRequests(first: 50": {"pullRequests": {"nodes": [], "pageInfo": {}}},
        "issues(first: 50": {"issues": {"nodes": [], "pageInfo": {}}},
        "pullRequests(first: 100": {"pullRequests": {"nodes": [], "pageInfo": {}}},
        "discussion(number": {"discussion": {"id": "D_1", "url": "u", "body": current}},
    }

    def answer(github: Any, args: Any, *, stdin: str | None = None) -> str:
        fake.calls.append(list(args))
        query = next((word for word in args if word.startswith("query=")), "")
        if "updateDiscussion" in query:
            assert stdin is not None
            sent.append(stdin)
            return json.dumps({"data": {"updateDiscussion": {"discussion": {"updatedAt": "t"}}}})
        for marker, value in replies.items():
            if marker in query:
                return json.dumps({"data": {"repository": value}})
        return "[]"  # the deploy run list

    fake.answer = answer
    return sent


@pytest.fixture
def scripted(monkeypatch: pytest.MonkeyPatch, fake: FakeGitHub) -> Any:
    from rotisserie.factory_console.github import GitHub

    def start(*, store: bool = True, current: str = "old prose") -> list[str]:
        sent = github_routes(fake, current=current)
        monkeypatch.setattr(
            GitHub,
            "_run",
            lambda self, args, stdin=None: fake.answer(self, args, stdin=stdin),
        )
        monkeypatch.setattr(board_command, "_snapshot", lambda context, via: snapshot(store=store))
        return sent

    return start


def test_showing_the_board_writes_nothing(scripted: Any) -> None:
    sent = scripted()

    code, out = invoke(["board", "--json"])

    assert code == 0
    assert json.loads(out)["baste"]["ok"] is True
    assert sent == []


def test_refresh_publishes_a_store_backed_board(scripted: Any) -> None:
    sent = scripted()

    code, _ = invoke(["board", "--refresh", "--discussion", "12"])

    assert code == 0
    assert len(sent) == 1 and board_publish.published_snapshot(sent[0]) is not None


def test_refresh_refuses_a_board_without_the_store(scripted: Any) -> None:
    sent = scripted(store=False)

    code, _ = invoke(["board", "--refresh", "--discussion", "12"])

    assert code != 0
    assert sent == []


def test_refresh_never_replaces_a_newer_board(scripted: Any) -> None:
    newer = board.build(
        repository=REPO,
        snapshot=snapshot(),
        pulls=[],
        issues=[],
        readiness=pr_ready.ReadyReport(pulls=()),
        deploy="success",
        now=datetime.now(UTC) + timedelta(days=3650),
    )
    sent = scripted(current=board_publish.render_markdown(newer))

    code, _ = invoke(["board", "--refresh", "--discussion", "12"])

    assert code == 0
    assert sent == []


def test_control_rooms_read_the_board_without_publishing() -> None:
    assert contract.read_command("board", {}) == ["board"]
