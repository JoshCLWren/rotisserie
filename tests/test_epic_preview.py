from __future__ import annotations

import json
from typing import cast

import pytest

from rotisserie import baste
from rotisserie.domain.epic_preview import END, START, Child, render
from rotisserie.factory_console.github import GitHub
from rotisserie.factory_console.service.epic_preview import preview


class FakeGitHub:
    repo = "owner/repo"

    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.responses: dict[str, object] = {
            "repos/owner/repo/issues/9": {"number": 9, "body": "Parent prose\n- [ ] #54\n"},
            "repos/owner/repo/issues?state=all&per_page=100": [
                [
                    {
                        "number": 11,
                        "state": "open",
                        "labels": [],
                        "body": "Part of #9.\n## Phase\n2\nBlocked by:\n- #12",
                    },
                    {"number": 90, "state": "open", "labels": [], "body": "Part of #90."},
                ],
                [
                    {
                        "number": 12,
                        "state": "closed",
                        "labels": [{"name": "phase:1"}],
                        "body": "Part of #9.\n## Phase: 99",
                    },
                    {"number": 13, "state": "open", "labels": [], "body": "See #9."},
                    {"number": 14, "state": "open", "pull_request": {}, "body": "Part of #9."},
                ],
            ],
            "repos/owner/repo/issues/9/sub_issues?per_page=100": [
                [{"number": 12, "html_url": "https://github.com/owner/repo/issues/12"}],
                [
                    {"number": 54, "html_url": "https://github.com/owner/repo/issues/54"},
                    {"number": 11, "html_url": "https://github.com/other/repo/issues/11"},
                ],
            ],
        }

    def gh(self, *args: str) -> str:
        self.calls.append(args)
        assert args[0] == "api"
        assert args[1:-1] in ((), ("--paginate", "--slurp"))
        return json.dumps(self.responses[args[-1]])


def test_preview_complete_paginated_inventory_and_links() -> None:
    gh = FakeGitHub()
    result = preview(cast(GitHub, gh), 9)
    expected = (
        "Parent prose\n- [ ] #54\n\n" + START + "\n\n"
        "### 1\n- [x] #12\n\n### 2\n- [ ] #11 (depends on: #12)\n" + END + "\n"
    )
    assert result["proposed_body"] == expected
    assert result["children"] == [
        {"number": 11, "closed": False, "phase": "2", "dependencies": (12,)},
        {"number": 12, "closed": True, "phase": "1", "dependencies": ()},
    ]
    assert result["missing_sub_issues"] == [11]
    assert result["existing_unmanaged_sub_issues"] == [54]
    assert result["other_repository_links"] == ["https://github.com/other/repo/issues/11"]
    assert len(gh.calls) == 3
    # Re-reading the preview as the current body produces no new change.
    gh.responses["repos/owner/repo/issues/9"] = {"number": 9, "body": expected}
    result = preview(cast(GitHub, gh), 9)
    assert result["body_changed"] is False
    assert result["proposed_body"] == expected


def test_preserves_every_byte_outside_managed_block() -> None:
    body = f"Intro\r\n- [ ] #22\r\n{START}\r\nold\r\n{END}\r\n尾"
    actual = render(body, [Child(2, False, "Phase A", ())])
    assert actual.startswith("Intro\r\n- [ ] #22\r\n" + START)
    assert actual.endswith(END + "\r\n尾")
    assert actual == render(actual, [Child(2, False, "Phase A", ())])


@pytest.mark.parametrize(
    "body",
    [START, END + "\n" + START, START + "\n" + START + "\n" + END, "prose " + START + "\n" + END],
)
def test_ambiguous_markers_fail_closed(body: str) -> None:
    with pytest.raises(ValueError):
        render(body, [])


def test_partial_inventory_and_pr_target_fail_closed() -> None:
    gh = FakeGitHub()
    gh.responses["repos/owner/repo/issues?state=all&per_page=100"] = [[], None]
    with pytest.raises(ValueError, match="Incomplete"):
        preview(cast(GitHub, gh), 9)
    gh.responses["repos/owner/repo/issues/9"] = {"number": 9, "pull_request": {}}
    with pytest.raises(ValueError, match="not the requested issue"):
        preview(cast(GitHub, gh), 9)


def test_cli_is_read_only_by_construction() -> None:
    parsed = baste.parser().parse_args(["factory", "epic", "sync", "issue:9", "--dry-run"])
    assert parsed.factory_command == "epic"
    assert parsed.action == "sync"
    assert parsed.target == "issue:9"
    with pytest.raises(SystemExit):
        baste.parser().parse_args(["factory", "epic", "sync", "issue:9", "--apply"])


def test_fenced_examples_are_not_children_or_owned_blocks() -> None:
    gh = FakeGitHub()
    gh.responses["repos/owner/repo/issues?state=all&per_page=100"] = [
        [
            {"number": 22, "state": "open", "labels": [], "body": "```md\nPart of #9.\n```"},
        ]
    ]
    result = preview(cast(GitHub, gh), 9)
    assert result["children"] == []
    with pytest.raises(ValueError, match="Ambiguous"):
        render(f"```md\n{START}\n{END}\n```", [])
