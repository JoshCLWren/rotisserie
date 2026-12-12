"""``gh issue|pr list|view`` fall back to REST when GitHub GraphQL is refused."""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import cast

import pytest
from test_factory_console import invoke  # type: ignore[import-not-found]

from rotisserie.factory_console import rest_listing
from rotisserie.factory_console.github import GitHub, GitHubGraphQLUnavailableError

REPO = "acme/widgets"

ISSUES = [
    {
        "number": 7,
        "title": "Seven",
        "body": None,
        "labels": [{"name": "bug", "color": "d73a4a", "description": None, "node_id": "L1"}],
        "created_at": "2026-12-01T00:00:00Z",
        "updated_at": "2026-12-02T00:00:00Z",
        "html_url": "https://github.com/acme/widgets/issues/7",
        "state": "open",
        "user": {"login": "josh", "type": "User"},
    },
    {"number": 8, "title": "A pull request row", "pull_request": {}, "labels": []},
]
PULL = {
    "number": 9,
    "title": "Nine",
    "body": "Fixes #7",
    "labels": [],
    "state": "open",
    "draft": True,
    "merged_at": None,
    "user": {"login": "bot", "type": "Bot"},
    "head": {"ref": "feature", "sha": "a" * 40, "repo": {"full_name": "fork/widgets"}},
    "base": {"ref": "main", "sha": "b" * 40, "repo": {"full_name": REPO}},
}
DETAIL = {**PULL, "mergeable": False, "mergeable_state": "dirty"}


def fetcher(calls: list[str]) -> rest_listing.Fetch:
    def fetch(path: str) -> rest_listing.JSON:
        calls.append(path)
        if path.startswith(f"repos/{REPO}/issues?"):
            return cast(rest_listing.JSON, ISSUES if "page=1" in path else [])
        if path.startswith(f"repos/{REPO}/pulls?"):
            return cast(rest_listing.JSON, [PULL])
        if path == f"repos/{REPO}/pulls/9":
            return cast(rest_listing.JSON, DETAIL)
        raise AssertionError(path)

    return fetch


def test_issue_list_skips_pull_requests_and_keeps_gh_field_names() -> None:
    args = ["issue", "list", "--repo", REPO, "--state", "open", "--json", "number,body,labels"]
    assert rest_listing.supported(args)
    rows = json.loads(rest_listing.run(args, fetcher([])))
    assert rows == [
        {
            "number": 7,
            "body": "",
            "labels": [{"id": "L1", "name": "bug", "color": "d73a4a", "description": ""}],
        }
    ]


def test_pr_list_reads_merge_state_once_per_pull_request() -> None:
    calls: list[str] = []
    fields = "number,isDraft,isCrossRepository,headRefOid,mergeable,mergeStateStatus,author"
    args = ["pr", "list", "-R", REPO, "--json", fields, "--limit", "500"]
    [row] = json.loads(rest_listing.run(args, fetcher(calls)))
    assert row == {
        "number": 9,
        "isDraft": True,
        "isCrossRepository": True,
        "headRefOid": "a" * 40,
        "mergeable": "CONFLICTING",
        "mergeStateStatus": "DIRTY",
        "author": {"login": "bot", "is_bot": True},
    }
    assert calls.count(f"repos/{REPO}/pulls/9") == 1


def test_view_reads_one_item() -> None:
    args = ["pr", "view", "9", "--repo", REPO, "--json", "state,mergeable,baseRefName"]
    assert json.loads(rest_listing.run(args, fetcher([]))) == {
        "state": "OPEN",
        "mergeable": "CONFLICTING",
        "baseRefName": "main",
    }


@pytest.mark.parametrize(
    "args",
    [
        ["pr", "view", "9", "--repo", REPO, "--json", "statusCheckRollup"],
        ["pr", "list", "--repo", REPO, "--json", "number", "--search", "label:x"],
        ["pr", "list", "--repo", REPO, "--state", "merged", "--json", "number"],
        ["issue", "list", "--json", "number"],
        ["pr", "checks", "9", "--repo", REPO, "--json", "state"],
        ["issue", "list", "--repo", REPO, "--json", "headRefName"],
    ],
)
def test_calls_it_cannot_reproduce_exactly_are_not_supported(args: list[str]) -> None:
    assert not rest_listing.supported(args)


def fake_gh(tmp_path: Path) -> tuple[Path, Path]:
    """A ``gh`` that refuses GraphQL list calls and answers ``api`` from files."""
    log = tmp_path / "calls.log"
    (tmp_path / "issues.json").write_text(json.dumps(ISSUES))
    script = tmp_path / "gh"
    script.write_text(
        "#!/bin/sh\n"
        f'echo "$*" >> "{log}"\n'
        'if [ "$1" = api ]; then\n'
        '  case "$2" in\n'
        f'    *page=1*) cat "{tmp_path / "issues.json"}" ;;\n'
        "    *) echo '[]' ;;\n"
        "  esac\n"
        "  exit 0\n"
        "fi\n"
        "echo 'HTTP 403: GitHub GraphQL is not available (https://api.github.com/graphql)' >&2\n"
        "exit 1\n"
    )
    script.chmod(0o755)
    return script, log


def test_github_falls_back_to_rest_and_stops_trying_graphql(tmp_path: Path) -> None:
    script, log = fake_gh(tmp_path)
    client = GitHub(REPO, executable=str(script))
    args = ("issue", "list", "--repo", REPO, "--state", "open", "--json", "number,title")
    expected = [{"number": 7, "title": "Seven"}]
    assert json.loads(client.gh(*args)) == expected
    assert json.loads(client.gh(*args)) == expected
    calls = log.read_text().splitlines()
    assert sum(call.startswith("issue list") for call in calls) == 1
    assert client.rest_only


def test_unsupported_calls_still_report_the_graphql_refusal(tmp_path: Path) -> None:
    script, _ = fake_gh(tmp_path)
    client = GitHub(REPO, executable=str(script))
    with pytest.raises(GitHubGraphQLUnavailableError):
        client.gh("pr", "view", "9", "--repo", REPO, "--json", "statusCheckRollup")


@pytest.mark.parametrize("changed_ref", ["head", "base"])
def test_pr_list_does_not_attach_mergeability_from_a_changed_revision(changed_ref: str) -> None:
    detail = {**DETAIL, changed_ref: {"sha": "c" * 40}}

    def fetch(path: str) -> rest_listing.JSON:
        return cast(rest_listing.JSON, [PULL] if "?" in path else detail)

    args = ["pr", "list", "-R", REPO, "--json", "headRefOid,mergeable,mergeStateStatus"]
    assert json.loads(rest_listing.run(args, fetch)) == [
        {"headRefOid": "a" * 40, "mergeable": "UNKNOWN", "mergeStateStatus": "UNKNOWN"}
    ]


def test_pr_list_caps_detail_reads_without_dropping_rows() -> None:
    pages: list[int] = []
    detail_numbers: list[int] = []

    def fetch(path: str) -> rest_listing.JSON:
        if "?" in path:
            page = int(path.rsplit("=", 1)[-1])
            pages.append(page)
            start = (page - 1) * 100 + 1
            return cast(
                rest_listing.JSON, [{**PULL, "number": n} for n in range(start, start + 100)]
            )
        number = int(path.rsplit("/", 1)[-1])
        detail_numbers.append(number)
        return cast(rest_listing.JSON, {**DETAIL, "number": number})

    args = [
        "pr",
        "list",
        "-R",
        REPO,
        "--limit",
        "500",
        "--json",
        "number,headRefOid,mergeable,mergeStateStatus",
    ]
    rows = json.loads(rest_listing.run(args, fetch))
    assert pages == [1, 2, 3, 4, 5]
    assert detail_numbers == list(range(1, 21))
    assert [row["number"] for row in rows] == list(range(1, 501))
    assert {row["headRefOid"] for row in rows} == {"a" * 40}
    assert {row["mergeable"] for row in rows[:20]} == {"CONFLICTING"}
    assert {row["mergeable"] for row in rows[20:]} == {"UNKNOWN"}
    assert {row["mergeStateStatus"] for row in rows[20:]} == {"UNKNOWN"}


def test_rest_board_preserves_rows_but_refuses_unverified_intake(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(_self: GitHub, args: Sequence[str], **_options: object) -> str:
        if args[0] in ("pr", "issue"):
            raise GitHubGraphQLUnavailableError("GraphQL denied")
        if args[0] == "api":
            path = args[1]
            assert "commits/HEAD" not in path, "intake must not run with unverified PR state"
            if "/issues?" in path:
                return json.dumps(ISSUES)
            if "/pulls?" in path:
                return json.dumps([PULL])
            if path.endswith("/pulls/9"):
                return json.dumps({**DETAIL, "head": {"sha": "c" * 40}})
        return "[]"

    monkeypatch.setattr(GitHub, "_run", fake_run)
    code, out = invoke(["--json", "why"])
    found = json.loads(out)
    assert code == 0
    assert found["ready"] == []
    assert found["open_issues"] == 1
    assert "could not verify merge state" in found["intake_problem"]


def test_rest_sync_holds_unverified_rows_and_checks_only_the_snapshot_head(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tagged = {
        **PULL,
        "head": {"ref": "factory/12-7-change", "sha": "a" * 40, "repo": {"full_name": REPO}},
        "draft": False,
        "labels": [{"name": "factory:review"}],
    }
    live = {**tagged, "mergeable": True, "mergeable_state": "clean"}
    calls: list[str] = []

    def fake_run(_self: GitHub, args: Sequence[str], **_options: object) -> str:
        if args[0] == "pr":
            raise GitHubGraphQLUnavailableError("GraphQL denied")
        if args[0] == "api":
            path = args[1]
            calls.append(path)
            if "/pulls?" in path:
                new_head = {**cast(dict[str, object], tagged["head"]), "sha": "d" * 40}
                return json.dumps([tagged, {**tagged, "number": 10, "head": new_head}])
            if path.endswith("/pulls/9"):
                return json.dumps(live)
            if path.endswith("/pulls/10"):
                return json.dumps({**live, "number": 10, "head": {"sha": "e" * 40}})
            if "/check-runs" in path:
                return json.dumps({"check_runs": []})
        return "[]"

    monkeypatch.setattr(GitHub, "_run", fake_run)
    _, out = invoke(["--json", "sync", "--all-stale", "--dry-run"])
    found = json.loads(out)
    assert found["candidates"] == []
    assert [row["pr"] for row in found["held"]] == [10]
    assert "/check-runs" in calls[-1] and "a" * 40 in calls[-1]
    assert sum(path.endswith("/pulls/9") for path in calls) == 1
