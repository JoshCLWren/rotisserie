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
            "repos/owner/repo/issues/9": {
                "number": 9,
                "id": 100009,
                "body": "Parent prose\n- [ ] #54\n",
            },
            "repos/owner/repo/issues?state=all&per_page=100": [
                [
                    {
                        "number": 11,
                        "id": 100011,
                        "state": "open",
                        "labels": [],
                        "body": "Part of #9.\n## Phase\n2\nBlocked by:\n- #12",
                    },
                    {
                        "number": 90,
                        "id": 100090,
                        "state": "open",
                        "labels": [],
                        "body": "Part of #90.",
                    },
                ],
                [
                    {
                        "number": 12,
                        "id": 100012,
                        "state": "closed",
                        "labels": [{"name": "phase:1"}],
                        "body": "Part of #9.\n## Phase: 99",
                    },
                    {"number": 13, "id": 100013, "state": "open", "labels": [], "body": "See #9."},
                    {
                        "number": 14,
                        "id": 100014,
                        "state": "open",
                        "pull_request": {},
                        "body": "Part of #9.",
                    },
                ],
            ],
            "repos/owner/repo/issues/9/sub_issues?per_page=100": [
                [
                    {
                        "number": 12,
                        "id": 100012,
                        "html_url": "https://github.com/owner/repo/issues/12",
                    }
                ],
                [
                    {
                        "number": 54,
                        "id": 100054,
                        "html_url": "https://github.com/owner/repo/issues/54",
                    },
                    {
                        "number": 11,
                        "id": 200011,
                        "html_url": "https://github.com/other/repo/issues/11",
                    },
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
    assert result["missing_sub_issue_links"] == [{"number": 11, "issue_id": 100011}]
    assert result["existing_unmanaged_sub_issues"] == [54]
    assert result["other_repository_links"] == ["https://github.com/other/repo/issues/11"]
    assert len(gh.calls) == 3
    # Re-reading the preview as the current body produces no new change.
    gh.responses["repos/owner/repo/issues/9"] = {"number": 9, "id": 100009, "body": expected}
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
    gh.responses["repos/owner/repo/issues/9"] = {"number": 9, "id": 100009, "pull_request": {}}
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
            {
                "number": 22,
                "id": 100022,
                "state": "open",
                "labels": [],
                "body": "```md\nPart of #9.\n```",
            },
        ]
    ]
    result = preview(cast(GitHub, gh), 9)
    assert result["children"] == []
    with pytest.raises(ValueError, match="Ambiguous"):
        render(f"```md\n{START}\n{END}\n```", [])


def test_parent_identity_is_repository_qualified_for_standalone_links() -> None:
    gh = FakeGitHub()
    gh.responses["repos/owner/repo/issues?state=all&per_page=100"] = [
        [
            {
                "number": 20,
                "id": 100020,
                "state": "open",
                "labels": [],
                "body": "Part of other/repo#9.",
            },
            {
                "number": 21,
                "id": 100021,
                "state": "open",
                "labels": [],
                "body": "Part of https://github.com/other/repo/issues/9",
            },
            {
                "number": 22,
                "id": 100022,
                "state": "open",
                "labels": [],
                "body": "Part of OWNER/Repo#9.",
            },
            {
                "number": 23,
                "id": 100023,
                "state": "closed",
                "labels": [],
                "body": "Part of https://github.com/owner/repo/issues/9.",
            },
            {"number": 24, "id": 100024, "state": "open", "labels": [], "body": "- Part of #9."},
            {"number": 25, "id": 100025, "state": "open", "labels": [], "body": "    Part of #9."},
        ]
    ]
    result = preview(cast(GitHub, gh), 9)
    children = cast(list[dict[str, object]], result["children"])
    assert [child["number"] for child in children] == [22, 23, 24]
    assert result["missing_sub_issues"] == [22, 23, 24]
    assert result["missing_sub_issue_links"] == [
        {"number": 22, "issue_id": 100022},
        {"number": 23, "issue_id": 100023},
        {"number": 24, "issue_id": 100024},
    ]


@pytest.mark.parametrize("fence", ["```md", "~~~text", "   ```"])
def test_unterminated_fence_refuses_append_without_change(fence: str) -> None:
    body = "Intro\n\n" + fence + "\nexample"
    with pytest.raises(ValueError, match="Unterminated"):
        render(body, [Child(2, False, "Phase A", ())])
    assert body == "Intro\n\n" + fence + "\nexample"


@pytest.mark.parametrize("indentation", ["    ", "\t", "  \t"])
def test_indented_marker_examples_are_preserved_and_not_owned(indentation: str) -> None:
    body = f"Intro\n\n{indentation}{START}\n{indentation}example\n{indentation}{END}\n"
    children = [Child(2, False, "Phase A", ())]
    proposed = render(body, children)
    assert proposed.startswith(body + "\n" + START + "\n")
    assert proposed.count(START) == proposed.count(END) == 2
    assert render(proposed, children) == proposed


def test_closed_fence_without_markers_allows_idempotent_append() -> None:
    body = "Intro\n\n```md\nexample\n```"
    proposed = render(body, [])
    assert proposed.startswith(body + "\n\n" + START)
    assert proposed == render(proposed, [])


@pytest.mark.parametrize(
    ("declaration", "expected"),
    [
        (
            "Blocked by [#12](https://github.com/owner/repo/issues/12) and OWNER/Repo#13"
            " and other/repo#15 and #16",
            (12, 13, 16),
        ),
        ("Depends on https://github.com/other/repo/issues/15", ()),
        ("Depends on #15", (15,)),
    ],
)
def test_preview_dependency_identity_uses_selected_repository(
    declaration: str, expected: tuple[int, ...]
) -> None:
    gh = FakeGitHub()
    gh.responses["repos/owner/repo/issues?state=all&per_page=100"] = [
        [
            {
                "number": 11,
                "id": 100011,
                "state": "open",
                "labels": [],
                "body": f"Part of #9.\n## Phase\n2\n{declaration}",
            },
            # Equal-number foreign references must not turn this local issue
            # into a dependency. It is not a selected child of the epic.
            {"number": 15, "id": 100015, "state": "open", "labels": [], "body": "Part of #90."},
        ]
    ]
    result = preview(cast(GitHub, gh), 9)
    assert result["children"] == [
        {"number": 11, "closed": False, "phase": "2", "dependencies": expected}
    ]
    dependencies = ", ".join(f"#{n}" for n in expected)
    suffix = f" (depends on: {dependencies})" if dependencies else ""
    assert f"- [ ] #11{suffix}\n" in cast(str, result["proposed_body"])
    assert result["missing_sub_issues"] == [11]
    assert result["missing_sub_issue_links"] == [{"number": 11, "issue_id": 100011}]
    assert result["existing_unmanaged_sub_issues"] == [12, 54]
    assert result["other_repository_links"] == ["https://github.com/other/repo/issues/11"]
    assert len(gh.calls) == 3


@pytest.mark.parametrize("bad_id", [None, True, 0, -1, "100011", 100009, 100012])
def test_ambiguous_or_invalid_child_database_id_fails_closed(bad_id: object) -> None:
    gh = FakeGitHub()
    pages = cast(
        list[list[dict[str, object]]],
        gh.responses["repos/owner/repo/issues?state=all&per_page=100"],
    )
    pages[0][0]["id"] = bad_id
    with pytest.raises(ValueError, match="issue ID"):
        preview(cast(GitHub, gh), 9)


def test_existing_link_identity_disagreement_fails_closed() -> None:
    gh = FakeGitHub()
    pages = cast(
        list[list[dict[str, object]]],
        gh.responses["repos/owner/repo/issues/9/sub_issues?per_page=100"],
    )
    pages[0][0]["id"] = 200012
    with pytest.raises(ValueError, match="issue ID"):
        preview(cast(GitHub, gh), 9)


def test_already_linked_children_require_no_link_plan() -> None:
    gh = FakeGitHub()
    pages = cast(
        list[list[dict[str, object]]],
        gh.responses["repos/owner/repo/issues/9/sub_issues?per_page=100"],
    )
    pages[0].append(
        {"number": 11, "id": 100011, "html_url": "https://github.com/owner/repo/issues/11"}
    )
    result = preview(cast(GitHub, gh), 9)
    assert result["missing_sub_issues"] == []
    assert result["missing_sub_issue_links"] == []


def test_duplicate_existing_link_across_pages_fails_closed() -> None:
    gh = FakeGitHub()
    pages = cast(
        list[list[dict[str, object]]],
        gh.responses["repos/owner/repo/issues/9/sub_issues?per_page=100"],
    )
    pages[1].append(pages[0][0].copy())
    with pytest.raises(ValueError, match="issue ID"):
        preview(cast(GitHub, gh), 9)
