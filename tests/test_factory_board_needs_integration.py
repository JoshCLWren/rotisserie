"""Board command integration with revision-pinned inputs and workflow routing."""

import base64
import json
from typing import Any

from test_factory_board import (  # type: ignore[import-not-found]
    HEAD,
    REPO,
    pull,
    scripted,
    snapshot,
)
from test_factory_console import (  # type: ignore[import-not-found]
    START,
    FakeGitHub,
    bridge_routes,
    fake,
    invoke,
    offer,
)

from rotisserie import control_contract as contract

__all__ = ["fake", "scripted"]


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
