"""The board's sources: immutable adopter config, safe issue paths, complete PR files."""

from __future__ import annotations

import base64
import json
from typing import Any, cast

import pytest

from rotisserie.factory_console.github import GitHub, GitHubError
from rotisserie.factory_console.service import board_needs


class Source:
    repo = "acme/widgets"

    def __init__(self) -> None:
        self.head = "reviewed"
        self.config = """
[[job_needs.checks]]
name = "audit"
paths = ["ui/*.audit.ts"]
tools = ["node", "browser"]
"""
        self.calls: list[tuple[str, dict[str, object]]] = []

    def repo_api(self, path: str, **kw: object) -> object:
        self.calls.append((path, kw))
        if path == "git/trees/HEAD?recursive=1":
            return {
                "sha": "tree-revision",
                "truncated": False,
                "tree": [
                    {"type": "blob", "path": ".rotisserie/config.toml", "sha": "rule-blob"},
                    {"type": "blob", "path": "ui/billing.audit.ts", "sha": "source"},
                ],
            }
        assert path == "git/blobs/rule-blob" and kw == {"final": "rule-blob"}
        return {
            "sha": "rule-blob",
            "encoding": "base64",
            "content": base64.b64encode(self.config.encode()).decode(),
        }

    def gh(self, *args: str) -> str:
        assert "n=9" in args and "cursor=next" in args
        return json.dumps(
            {
                "data": {
                    "repository": {
                        "pullRequest": {
                            "headRefOid": self.head,
                            "files": {
                                "nodes": [{"path": "ui/deleted.audit.ts"}],
                                "pageInfo": {"hasNextPage": False},
                            },
                        }
                    }
                }
            }
        )


def _pull() -> dict[str, Any]:
    return {
        "number": 9,
        "headRefOid": "reviewed",
        "changedFiles": 2,
        "files": {
            "nodes": [{"path": "README.md"}],
            "pageInfo": {"hasNextPage": True, "endCursor": "next"},
        },
    }


def test_repo_pinned_rules_for_issue_and_paginated_pull() -> None:
    source = Source()
    github = cast(GitHub, source)
    policy = board_needs.read(github)
    assert policy.tree_sha == "tree-revision"
    assert policy.issue({"body": "Fix `billing.audit.ts`"}).tools == ("node", "browser")
    assert policy.issue({"body": "Use Docker and Rust"}).note == "Not known: names no files"
    [pull] = board_needs.complete_pull_files(github, [_pull()])
    found = policy.pull(pull)
    assert found.tools == ("node", "browser")
    assert found.paths == ("README.md", "ui/deleted.audit.ts")
    assert found.checks == ("audit",)


def test_no_partial_inventory_after_head_change_or_short_page() -> None:
    source = Source()
    source.head = "changed"
    policy = board_needs.read(cast(GitHub, source))
    for original in (_pull(), {**_pull(), "changedFiles": 3}):
        [result] = board_needs.complete_pull_files(cast(GitHub, source), [original])
        needs = policy.pull(result)
        assert not needs.inventory_complete
        assert needs.paths == needs.checks == needs.tools == ()
        assert "file inventory" in needs.note
        source.head = "reviewed"


def test_partial_repository_tree_is_not_used_as_file_inventory() -> None:
    class Truncated(Source):
        def repo_api(self, path: str, **kw: object) -> object:
            return {"sha": "truncated", "truncated": True, "tree": []}

    with pytest.raises(GitHubError, match="incomplete default-branch"):
        board_needs.read(cast(GitHub, Truncated()))


def test_invalid_check_definition_cannot_turn_required_tools_into_any() -> None:
    source = Source()
    source.config = source.config.replace('["node", "browser"]', '["Docker"]')
    with pytest.raises(GitHubError, match="invalid .rotisserie/config.toml"):
        board_needs.read(cast(GitHub, source))


@pytest.mark.parametrize(
    "files",
    [
        {"nodes": [{"path": "ui/billing.audit.ts"}]},
        {"nodes": [{"path": ""}], "pageInfo": {"hasNextPage": False}},
        {
            "nodes": [{"path": "ui/billing.audit.ts"}, {"path": "ui/billing.audit.ts"}],
            "pageInfo": {"hasNextPage": False},
        },
    ],
)
def test_malformed_first_page_or_duplicate_paths_are_unknown(files: dict[str, Any]) -> None:
    source = Source()
    github = cast(GitHub, source)
    policy = board_needs.read(github)
    pull = {**_pull(), "changedFiles": len(files["nodes"]), "files": files}
    [row] = board_needs.complete_pull_files(github, [pull])
    needs = policy.pull(row)
    assert not needs.inventory_complete
    assert needs.paths == needs.checks == needs.tools == ()
