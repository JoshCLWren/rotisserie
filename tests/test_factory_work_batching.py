"""Status-path GraphQL batching: open items and the snapshot in one request.

``current_work`` used to spend one REST page per 100 open items plus a
separate REST contents read for the published snapshot. The batched read
aliases both connections (and the snapshot file, first round only) into
one GraphQL request per round, with the paged REST read as fallback when
GraphQL cannot answer — identical ordering and limit semantics either way.
"""

from __future__ import annotations

import base64
import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import cast

import pytest

from rotisserie.factory_console.github import JSON, GitHub, GitHubError, Obj
from rotisserie.factory_console.work import (
    _connection_page,
    _graphql_open_page,
    current_work,
    open_items,
)

REPO = "acme/widgets"
BASE = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)
WORKER = "1099857538500"


@dataclass
class Fake:
    """Scripted ``gh api`` responses keyed by regex; records every call."""

    routes: dict[str, JSON | Callable[[list[str]], JSON]] = field(default_factory=dict)
    graphql_handler: Callable[[dict[str, str]], JSON] | None = None
    calls: list[list[str]] = field(default_factory=list)

    def __call__(self, github: GitHub, args: Sequence[str], *, stdin: str | None = None) -> str:
        argv = list(args)
        self.calls.append(argv)
        if argv[0] != "api":
            return ""
        if "graphql" in argv:
            fields = {
                argv[index + 1].split("=", 1)[0]: argv[index + 1].split("=", 1)[1]
                for index, item in enumerate(argv)
                if item == "-f" and index + 1 < len(argv)
            }
            if self.graphql_handler is None:
                return json.dumps({})
            return json.dumps(self.graphql_handler(fields))
        path = next(
            item
            for index, item in enumerate(argv[1:], start=1)
            if not item.startswith("-") and argv[index - 1] not in ("-f", "--method")
        )
        method = argv[argv.index("--method") + 1] if "--method" in argv else "GET"
        raw = any("Accept: application/vnd.github.raw" in item for item in argv)
        for pattern, value in self.routes.items():
            verb, _, regex = pattern.partition(" ") if " " in pattern else ("GET", "", pattern)
            if verb == method and re.search(regex, path):
                found = value(argv) if callable(value) else value
                if raw and isinstance(found, dict) and set(found) == {"content"}:
                    encoded = found.get("content")
                    return base64.b64decode(encoded).decode() if isinstance(encoded, str) else ""
                return json.dumps(found)
        return json.dumps({})

    def paths(self) -> list[str]:
        found: list[str] = []
        for call in self.calls:
            found.extend(item for item in call if "issues?" in item or "contents/" in item)
        return found

    def graphql_calls(self) -> list[list[str]]:
        return [call for call in self.calls if "graphql" in call]


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> Fake:
    found = Fake()
    monkeypatch.setattr(
        GitHub,
        "_run",
        lambda self, args, stdin=None, allow_exit_one=False: found(self, args),
    )
    return found


def node(number: int, labels: Sequence[str], *, hours: int) -> Obj:
    label_nodes: list[JSON] = [cast(JSON, {"name": name}) for name in labels]
    labels_field: Obj = {"nodes": label_nodes}
    return {
        "number": number,
        "title": f"Item {number}",
        "updatedAt": (BASE + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "url": f"https://github.com/{REPO}/issues/{number}",
        "labels": labels_field,
    }


def page(rows: list[Obj], *, cursor: str = "") -> Obj:
    return {
        "pageInfo": {"hasNextPage": bool(cursor), "endCursor": cursor or None},
        "nodes": cast(list[JSON], rows),
    }


def snapshot_alias(text: str) -> Obj:
    return {"target": {"file": {"text": text}}}


SNAPSHOT = json.dumps(
    {
        "workers": [
            {
                "worker": WORKER,
                "runtime_source": "opencode-free",
                "runtime_model": "subq-savant-1.4-free",
            }
        ]
    }
)


def test_current_work_reads_open_items_and_snapshot_in_one_graphql_call(fake: Fake) -> None:
    def handler(fields: dict[str, str]) -> JSON:
        return {
            "data": {
                "repository": {
                    "issues": page([node(31, [f"factory:{WORKER}"], hours=3)]),
                    "pullRequests": page([node(32, ["factory:review"], hours=2)]),
                    "snapshot": snapshot_alias(SNAPSHOT),
                }
            }
        }

    fake.graphql_handler = handler
    # A REST snapshot with different models must never be consulted.
    fake.routes[r"contents/factory-status-snapshot\.json"] = {
        "content": "",
    }

    work = current_work(GitHub(REPO), with_session=False)

    assert [(item.kind, item.number) for item in work] == [("issue", 31)]
    assert work[0].owner == WORKER
    assert work[0].runtime_source == "opencode-free"
    assert work[0].runtime_model == "subq-savant-1.4-free"
    # Before: open-items REST page(s) + snapshot contents read + run lists.
    # Now the items and the snapshot ride one GraphQL request.
    assert len(fake.graphql_calls()) == 1
    assert fake.paths() == []
    query = next(
        arg[len("query=") :]
        for call in fake.graphql_calls()
        for arg in call
        if arg.startswith("query=")
    )
    assert "pullRequests(" in query and "issues(" in query
    assert 'snapshot: ref(qualifiedName: "refs/heads/factory-status-live")' in query
    assert 'file(path: "factory-status-snapshot.json")' in query


def test_open_items_paginates_both_connections_and_applies_the_limit(fake: Fake) -> None:
    issue_pages = {
        "": page([node(1, [], hours=10), node(2, [], hours=8)], cursor="issues-2"),
        "issues-2": page([node(3, [], hours=6), node(4, [], hours=4)]),
    }
    pull_pages = {
        "": page([node(11, [], hours=9), node(12, [], hours=7)], cursor="pulls-2"),
        "pulls-2": page([node(13, [], hours=5)]),
    }

    def handler(fields: dict[str, str]) -> JSON:
        return {
            "data": {
                "repository": {
                    "issues": issue_pages[fields.get("issuesAfter", "")],
                    "pullRequests": pull_pages[fields.get("pullsAfter", "")],
                }
            }
        }

    fake.graphql_handler = handler

    found = open_items(GitHub(REPO), limit=3)

    # The REST read returned the merged newest-first window capped at the
    # limit (10, 9, 8); the batched read fetches a second round because the
    # issues tail (8) is not yet strictly older than that window's edge.
    assert [(item.kind, item.number) for item in found] == [
        ("issue", 1),
        ("pr", 11),
        ("issue", 2),
    ]
    assert len(fake.graphql_calls()) == 2
    second = fake.graphql_calls()[1]
    assert "issuesAfter=issues-2" in second
    assert "pullsAfter=pulls-2" in second
    assert not any("snapshot:" in arg for arg in second)
    assert fake.paths() == []


def test_open_items_tie_at_the_limit_edge_fetches_until_exhausted(fake: Fake) -> None:
    issue_pages = {
        "": page([node(1, [], hours=5), node(2, [], hours=5)], cursor="issues-2"),
        "issues-2": page([node(3, [], hours=5)]),
    }

    def handler(fields: dict[str, str]) -> JSON:
        return {
            "data": {
                "repository": {
                    "issues": issue_pages[fields.get("issuesAfter", "")],
                    "pullRequests": page([node(11, [], hours=5)]),
                }
            }
        }

    fake.graphql_handler = handler

    found = open_items(GitHub(REPO), limit=2)

    # Every tail ties at the window edge, so no round can prove the window
    # complete until both connections are exhausted: nothing is truncated
    # silently, and the result is still the newest-first top two.
    assert len(found) == 2
    assert len(fake.graphql_calls()) == 2


def test_unreadable_batched_snapshot_degrades_without_a_rest_read(fake: Fake) -> None:
    def handler(fields: dict[str, str]) -> JSON:
        return {
            "data": {
                "repository": {
                    "issues": page([node(31, [f"factory:{WORKER}"], hours=3)]),
                    "pullRequests": page([]),
                    "snapshot": snapshot_alias("not json"),
                }
            }
        }

    fake.graphql_handler = handler

    work = current_work(GitHub(REPO), with_session=False)

    assert [item.number for item in work] == [31]
    assert work[0].runtime_source == ""
    assert len(fake.graphql_calls()) == 1
    assert fake.paths() == []


def test_graphql_failure_falls_back_to_the_rest_reads(fake: Fake) -> None:
    def handler(fields: dict[str, str]) -> JSON:
        raise GitHubError("GraphQL is not available to this login")

    fake.graphql_handler = handler
    fake.routes[r"issues\?state=open&per_page=100&page=1&sort=updated"] = [
        {
            "number": 31,
            "title": "Legacy identity",
            "labels": [{"name": f"factory:{WORKER}"}],
            "updated_at": "2026-12-09T15:00:00Z",
            "html_url": f"https://github.com/{REPO}/issues/31",
        }
    ]
    snapshot = {
        "workers": [
            {
                "worker": WORKER,
                "runtime_source": "opencode-free",
                "runtime_model": "rest-model",
            }
        ]
    }
    fake.routes[r"contents/factory-status-snapshot\.json"] = {
        "content": base64.b64encode(json.dumps(snapshot).encode()).decode(),
    }

    work = current_work(GitHub(REPO), with_session=False)

    assert [(item.kind, item.number) for item in work] == [("issue", 31)]
    assert work[0].runtime_model == "rest-model"
    assert len(fake.graphql_calls()) == 1
    assert any("issues?" in path for path in fake.paths())
    assert any("contents/" in path for path in fake.paths())


def test_graphql_errors_with_null_nodes_falls_back_to_the_rest_reads(fake: Fake) -> None:
    def handler(fields: dict[str, str]) -> JSON:
        # A partial-data reply: top-level errors with both connections
        # present but their nodes null. Reading that as two empty,
        # exhausted connections would silently lose every item.
        empty_page: Obj = {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": None}
        return {
            "data": {
                "repository": {
                    "issues": empty_page,
                    "pullRequests": empty_page,
                    "snapshot": snapshot_alias(SNAPSHOT),
                }
            },
            "errors": [{"message": "partial failure"}],
        }

    fake.graphql_handler = handler
    fake.routes[r"issues\?state=open&per_page=100&page=1&sort=updated"] = [
        {
            "number": 31,
            "title": "Legacy identity",
            "labels": [{"name": f"factory:{WORKER}"}],
            "updated_at": "2026-12-09T15:00:00Z",
            "html_url": f"https://github.com/{REPO}/issues/31",
        },
        {
            "number": 32,
            "title": "Second identity",
            "pull_request": {},
            "labels": [{"name": f"factory:{WORKER}"}],
            "updated_at": "2026-12-09T14:00:00Z",
            "html_url": f"https://github.com/{REPO}/pull/32",
        },
    ]
    snapshot = {
        "workers": [
            {
                "worker": WORKER,
                "runtime_source": "opencode-free",
                "runtime_model": "rest-model",
            }
        ]
    }
    fake.routes[r"contents/factory-status-snapshot\.json"] = {
        "content": base64.b64encode(json.dumps(snapshot).encode()).decode(),
    }

    work = current_work(GitHub(REPO), with_session=False)

    # The full REST item set comes back, with the REST snapshot's model —
    # nothing was silently read as an empty window.
    assert [(item.kind, item.number) for item in work] == [("issue", 31), ("pr", 32)]
    assert work[0].runtime_model == "rest-model"
    assert len(fake.graphql_calls()) == 1
    assert any("issues?" in path for path in fake.paths())
    assert any("contents/" in path for path in fake.paths())


def test_graphql_page_with_errors_is_rejected_even_when_nodes_parse(fake: Fake) -> None:
    # Direct validation pin: the reply's nodes are well-formed and a page
    # of progress could be made from them, but the top-level errors must
    # still reject the whole reply (the previous head returned it).
    def handler(fields: dict[str, str]) -> JSON:
        return {
            "data": {
                "repository": {
                    "issues": page([node(31, [], hours=3)]),
                    "pullRequests": page([]),
                }
            },
            "errors": [{"message": "partial failure"}],
        }

    fake.graphql_handler = handler

    assert _graphql_open_page(GitHub(REPO), issues_after="", pulls_after="", snapshot=True) is None


def test_connection_with_null_nodes_and_a_cursor_is_rejected() -> None:
    # Direct validation pin: ``nodes: null`` beside a live cursor must not
    # read as an empty page that advances pagination (the previous head
    # returned ``([], True, cursor)`` here). A missing nodes key is the
    # same shape and equally rejected.
    with_cursor: JSON = {
        "pageInfo": {"hasNextPage": True, "endCursor": "abc"},
        "nodes": None,
    }
    assert _connection_page({"issues": with_cursor}, "issues") is None
    without_nodes: JSON = {"pageInfo": {"hasNextPage": False, "endCursor": None}}
    assert _connection_page({"issues": without_nodes}, "issues") is None


def test_exhausted_connection_leaves_later_rounds_without_duplicating(fake: Fake) -> None:
    def handler(fields: dict[str, str]) -> JSON:
        if fields.get("pullsAfter") == "pulls-2":
            repository: dict[str, JSON] = {
                "pullRequests": page([node(13, [], hours=5)]),
            }
            if "issues(first:" in fields.get("query", ""):
                # What a server answers when the exhausted issues
                # connection is re-requested from its stale empty cursor:
                # its first page again, duplicating items 1 and 2.
                repository["issues"] = page([node(1, [], hours=10), node(2, [], hours=8)])
            return {"data": {"repository": repository}}
        return {
            "data": {
                "repository": {
                    "issues": page([node(1, [], hours=10), node(2, [], hours=8)]),
                    "pullRequests": page(
                        [node(11, [], hours=9), node(12, [], hours=8)], cursor="pulls-2"
                    ),
                }
            }
        }

    fake.graphql_handler = handler

    found = open_items(GitHub(REPO), limit=3)

    # The issues connection exhausts in round 1 and leaves the query, so
    # round 2 is pullRequests-only and the merged window has no repeats.
    assert [(item.kind, item.number) for item in found] == [
        ("issue", 1),
        ("pr", 11),
        ("issue", 2),
    ]
    assert len(fake.graphql_calls()) == 2
    second_query = next(
        arg[len("query=") :] for arg in fake.graphql_calls()[1] if arg.startswith("query=")
    )
    assert "issues(first:" not in second_query
    assert "pullRequests(first:" in second_query
    assert fake.paths() == []
