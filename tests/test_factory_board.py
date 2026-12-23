"""``baste board``: a derived view of ``baste ready`` plus live pull request facts."""

from __future__ import annotations

import base64
import html
import json
import re
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from test_factory_console import (  # type: ignore[import-not-found]
    START,
    FakeGitHub,
    bridge_routes,
    fake,
    invoke,
    offer,
)

from rotisserie import control_contract as contract
from rotisserie.domain.job_needs import PathIndex, rules
from rotisserie.factory_console.commands import board as board_command
from rotisserie.factory_console.github import GitHub
from rotisserie.factory_console.service import board, board_needs, board_publish, frontier, pr_ready

__all__ = ["fake"]

REPO = "acme/widgets"
NOW = datetime(2026, 11, 25, 18, 0, tzinfo=UTC)
HEAD = "a" * 40


def snapshot(
    *offers: dict[str, object], store: bool = True, holds: Any = (), at: datetime = NOW
) -> dict[str, object]:
    return {
        "generated_at": at.isoformat(),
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
        policy=board_needs.Policy(
            HEAD,
            PathIndex(["frontend/src/a.tsx", "db/b.sql"]),
            rules(
                {
                    "job_needs": {
                        "checks": [
                            {"name": "frontend", "paths": ["frontend/*"], "tools": ["node"]},
                            {"name": "sql", "paths": ["db/*.sql"], "tools": ["postgres"]},
                        ]
                    }
                }
            ),
        ),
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


def test_a_direct_read_keeps_the_offer_details() -> None:
    entry = {**offer("issue:4", "implement"), "ready": True, "instruction": "Do the work"}
    direct = {**snapshot(), "offers": (entry,)}

    row = rows(build(direct))["issue:4"]

    assert row["title"] == "Work on issue:4"
    assert row["next_action"] == "implement: Do the work"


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
    assert board.ownership({"agent:a"}, {"operation": "external:b/agent.a"})[1] == []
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


HOSTILE = (
    "@everyone #12 GH-7 acme/widgets#3 https://github.com/acme/widgets/issues/4 "
    "www.github.com | ``` ## Machine-readable queue"
)


def test_published_markdown_carries_the_store_backed_snapshot_and_no_live_mentions() -> None:
    held = {"target": "issue:5", "reasons": ["waits for @someone on #8"]}
    data = build(
        snapshot(offer("pr:9", "review"), holds=[held]),
        pulls=[pull(9, title=HOSTILE)],
        issues=[labelled(5)],
    )

    body = board_publish.render_markdown(data)

    assert board_publish.published_snapshot(body) == NOW.replace(tzinfo=None)
    prose = body.split(board_publish.MACHINE_HEADING)[0]
    # The board's own links are deliberate; everything else must stay inert.
    prose = re.sub(r"\]\(https://[^)]*\)", "]", prose).replace("#5:", "")
    # GitHub decodes entities before it looks for mentions and references.
    seen = html.unescape(prose)
    for live in (r"@\w", r"#\d", r"GH-\d", r"://", r"/\d", r"www\."):
        assert not re.search(live, seen, re.IGNORECASE), live
    assert "everyone" in seen
    unread = build(snapshot(store=False))
    assert board_publish.published_snapshot(board_publish.render_markdown(unread)) is None


def crowded(ready: int, waiting: int) -> Any:
    numbers = range(1, ready + waiting + 1)
    return build(
        snapshot(
            *(offer(f"pr:{n}", "review") for n in numbers if n <= ready),
            holds=[{"target": "issue:9000", "reasons": ["cooling " * 40]}],
        ),
        pulls=[pull(n, title="A long pull request title " * 8) for n in numbers],
        issues=[labelled(9000), labelled(9001, "factory:claimed")],
    )


def published_json(body: str) -> Any:
    return json.loads(body.split("```json\n")[1].rsplit("\n```", 1)[0])


def test_an_oversized_board_drops_detail_before_executable_rows() -> None:
    data = crowded(ready=10, waiting=60)

    body = board_publish.render_markdown(data)

    assert len(body) <= board_publish.DISCUSSION_BODY_LIMIT
    shown = published_json(body)
    assert [row["target"] for row in shown["queue"] if row["executable"]] == [
        f"pr:{n}" for n in range(1, 11)
    ]
    assert 10 < len(shown["queue"]) < 70
    assert "held_issues" not in shown and shown["omitted"]
    assert f"{70 - len(shown['queue'])} of 60 non-executable rows" in body
    assert board_publish.published_snapshot(body) is not None


def test_a_board_within_the_limit_is_not_trimmed() -> None:
    body = board_publish.render_markdown(crowded(ready=1, waiting=1))

    assert "omitted" not in published_json(body) and "Trimmed" not in body


def test_executable_rows_that_cannot_fit_are_never_sent(scripted: Any) -> None:
    with pytest.raises(ValueError, match="discussion limit"):
        board_publish.render_markdown(crowded(ready=90, waiting=0))
    sent = scripted(pulls=90)

    code, out = invoke(["board", "--refresh", "--discussion", "12"])

    assert code != 0 and "discussion limit" in out
    assert sent == []


def test_store_leases_and_pool_reasons_reach_the_board() -> None:
    lease: dict[str, object] = {"worker": "factory:7", "expires_at": "later"}
    found = frontier.from_snapshot(
        REPO,
        now=NOW,
        issues=[{"number": 4, "title": "Four", "body": "", "labels": []}],
        prs=[{"number": 9, "title": "Nine", "body": "", "labels": [], "headRefOid": HEAD}],
        candidates=[],
        issue_verdicts={},
        leases={4: lease, 9: lease},
        lease_problem="",
        review_limit=1,
        wip_limit=1,
        review_backlog=0,
        pr_wip=0,
        pool_held={"pr:9": "cooling after an empty attempt"},
        store_checked=True,
    ).to_dict()

    data = build(found, pulls=[pull(9)], issues=[labelled(4, "factory:unowned")])

    row = rows(data)["pr:9"]
    assert row["lease"] == lease and row["owner"] == "factory:7"
    assert row["why_not"] == ["cooling after an empty attempt"]
    assert data["ownership_conflicts"] == [
        {"target": "issue:4", "conflicts": ["labelled factory:unowned but the store holds a lease"]}
    ]


def github_routes(
    fake: FakeGitHub,
    *,
    current: str = "old prose",
    found: bool = True,
    confirmed: bool = True,
    pulls: int = 0,
    variable: str = "",
) -> list[str]:
    """Route the board's GitHub reads; returns the bodies the mutation was sent."""
    sent: list[str] = []
    empty: dict[str, object] = {"nodes": [], "pageInfo": {}}
    listed = {
        "nodes": [pull(n, title="A long pull request title " * 8) for n in range(1, pulls + 1)],
        "pageInfo": {},
    }
    discussion = {"id": "D_1", "url": "u", "body": current} if found else None
    replies: dict[str, dict[str, object]] = {
        "pullRequests(first: 50": {"pullRequests": listed},
        "issues(first: 50": {"issues": empty},
        "pullRequests(first: 100": {"pullRequests": empty},
        "discussion(number": {"discussion": discussion},
    }

    def answer(github: Any, args: Any, *, stdin: str | None = None) -> str:
        query = next((word for word in args if word.startswith("query=")), "")
        if "updateDiscussion" in query:
            assert stdin is not None
            sent.append(stdin)
            record = {"updatedAt": "t"} if confirmed else {}
            return json.dumps({"data": {"updateDiscussion": {"discussion": record}}})
        for marker, value in replies.items():
            if marker in query:
                if "discussion(number" in marker:
                    fake.calls.append(list(args))
                return json.dumps({"data": {"repository": value}})
        if list(args) == ["api", f"repos/{REPO}/git/trees/HEAD?recursive=1"]:
            return json.dumps({"sha": HEAD, "truncated": False, "tree": []})
        if args[:2] == ["run", "list"]:
            return "[]"
        if args[:2] == ["variable", "list"]:
            rows = [{"name": board_publish.DISCUSSION_VARIABLE, "value": variable}]
            return json.dumps(rows if variable else [])
        return str(fake(github, args, stdin=stdin))

    fake.answer = answer
    return sent


@pytest.fixture
def scripted(monkeypatch: pytest.MonkeyPatch, fake: FakeGitHub) -> Any:
    def start(
        *, store: bool = True, frontier_at: datetime = START, real: bool = False, **routes: Any
    ) -> list[str]:
        sent = github_routes(fake, **routes)
        monkeypatch.setattr(
            GitHub,
            "_run",
            lambda self, args, stdin=None: fake.answer(self, args, stdin=stdin),
        )
        if not real:
            count = routes.get("pulls", 0)
            offers = [offer(f"pr:{n}", "review") for n in range(1, count + 1)]
            monkeypatch.setattr(
                board_command,
                "_snapshot",
                lambda context, via: snapshot(*offers, store=store, at=frontier_at),
            )
        return sent

    return start


def test_board_command_reads_pinned_adopter_rules_and_all_pull_file_pages(
    scripted: Any, fake: FakeGitHub
) -> None:
    scripted(pulls=1)
    default_answer = fake.answer
    assert default_answer is not None
    source = '[[job_needs.checks]]\nname="browser audit"\npaths=["ui/*.ts"]\ntools=["browser"]'
    first = pull(
        1,
        changedFiles=2,
        files={
            "nodes": [{"path": "README.md"}],
            "pageInfo": {"hasNextPage": True, "endCursor": "X"},
        },
    )

    def answer(github: Any, args: Any, *, stdin: str | None = None) -> str:
        def response(connection: str, value: object) -> str:
            return json.dumps({"data": {"repository": {connection: value}}})

        if f"repos/{REPO}/git/trees/HEAD?recursive=1" in args:
            return json.dumps(
                {
                    "sha": "tree",
                    "truncated": False,
                    "tree": [
                        {"type": "blob", "path": ".rotisserie/config.toml", "sha": "rule"},
                    ],
                }
            )
        if f"repos/{REPO}/git/blobs/rule" in args:
            return json.dumps(
                {
                    "sha": "rule",
                    "encoding": "base64",
                    "content": base64.b64encode(source.encode()).decode(),
                }
            )
        query = next((a for a in args if a.startswith("query=")), "")
        if "pullRequests(first: 50" in query:
            return response("pullRequests", {"nodes": [first], "pageInfo": {}})
        if "cursor=X" in args:
            return response(
                "pullRequest",
                {
                    "headRefOid": HEAD,
                    "files": {
                        "nodes": [{"path": "ui/new.ts"}],
                        "pageInfo": {"hasNextPage": False},
                    },
                },
            )
        return str(default_answer(github, args, stdin=stdin))

    fake.answer = answer
    code, out = invoke(["board", "--json"])
    assert code == 0, out
    data = json.loads(out)
    assert data["needs_tree_sha"] == "tree"
    assert data["queue"][0]["needs"] == ["browser"]
    assert data["queue"][0]["needs_checks"] == ["browser audit"]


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


def published_at(at: datetime) -> str:
    return board_publish.render_markdown(build(snapshot(at=at)))


def test_a_board_read_earlier_never_replaces_one_read_later(scripted: Any) -> None:
    sent = scripted(
        current=published_at(START - timedelta(seconds=30)),
        frontier_at=START - timedelta(minutes=9),
    )

    code, _ = invoke(["board", "--refresh", "--discussion", "12"])

    assert code == 0
    assert sent == []


def test_the_snapshot_is_stamped_when_the_work_list_was_read(scripted: Any) -> None:
    taken = START - timedelta(minutes=9)
    sent = scripted(current=published_at(START - timedelta(minutes=20)), frontier_at=taken)

    invoke(["board", "--refresh", "--discussion", "12"])

    assert board_publish.published_snapshot(sent[0]) == taken.replace(tzinfo=None)


def test_print_shows_the_markdown_and_writes_nothing(scripted: Any) -> None:
    sent = scripted()

    code, out = invoke(["board", "--print"])

    assert code == 0
    assert board_publish.published_snapshot(out) == START.replace(tzinfo=None)
    assert sent == []


def test_the_repository_variable_names_the_discussion(scripted: Any, fake: FakeGitHub) -> None:
    sent = scripted(variable="34")

    code, out = invoke(["board", "--refresh"])

    assert code == 0, out
    assert len(sent) == 1
    assert any("number=34" in call for call in fake.calls)


def test_refresh_without_a_named_discussion_sends_nothing(scripted: Any) -> None:
    sent = scripted()

    code, out = invoke(["board", "--refresh"])

    assert code != 0 and board_publish.DISCUSSION_VARIABLE in out
    assert sent == []


def test_a_missing_discussion_is_reported(scripted: Any) -> None:
    sent = scripted(found=False)

    code, out = invoke(["board", "--refresh", "--discussion", "12"])

    assert code != 0 and "was not found" in out
    assert sent == []


def test_an_unconfirmed_update_is_a_failure(scripted: Any) -> None:
    sent = scripted(confirmed=False)

    code, out = invoke(["board", "--refresh", "--discussion", "12"])

    assert code != 0 and "did not confirm" in out
    assert len(sent) == 1 and "Board published" not in out


def test_via_github_builds_the_board_from_the_workflow_list(
    scripted: Any, fake: FakeGitHub
) -> None:
    bridge_routes(fake)
    fake.artifacts["rotisserie-work-frontier-900"] = {
        **snapshot(offer("pr:1", "review"), at=START),
        "store_checked": True,
    }
    sent = scripted(real=True, pulls=1)

    code, out = invoke(["board", "--via", "github", "--json"])

    assert code == 0, out
    data = json.loads(out)
    assert data["baste"]["ok"] is True
    assert [row["target"] for row in data["queue"] if row["executable"]] == ["pr:1"]
    assert any(call[0] == "workflow" for call in fake.calls)
    assert sent == []


def test_control_rooms_read_the_board_without_publishing() -> None:
    assert contract.read_command("board", {}) == ["board"]
