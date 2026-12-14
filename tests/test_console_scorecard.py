"""``baste scorecard``: deterministic fixtures for every metric and its unknowns."""

from __future__ import annotations

import base64
import json
from datetime import datetime, timedelta
from typing import Any

import pytest
from test_factory_console import (  # type: ignore[import-not-found]
    START,
    FakeGitHub,
    fake,
    invoke,
)

from rotisserie import baste
from rotisserie.factory_console.commands import scorecard as command
from rotisserie.factory_console.service import scorecard_detail

__all__ = ["fake"]

NOW: datetime = START
MERGE_CONFLICT = "factory:merge-conflict"


def stamp(hours: float) -> str:
    return (NOW - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha(number: int, index: int) -> str:
    return f"{number:04x}{index:036x}"


def commit(number: int, index: int, *, merge: bool = False) -> dict[str, Any]:
    parents = [{"sha": sha(number, index - 1)}, {"sha": "f" * 40}] if merge else [{"sha": "a"}]
    message = f"Merge branch 'main' into factory/{number}-x" if merge else f"feat: {index}"
    return {"sha": sha(number, index), "parents": parents, "commit": {"message": message}}


def pull(
    number: int,
    *,
    created: float,
    merged: float | None,
    syncs: int = 0,
    labels: tuple[str, ...] = ("factory:review",),
) -> dict[str, Any]:
    return {
        "number": number,
        "title": f"factory change {number}",
        "html_url": f"https://github.com/acme/widgets/pull/{number}",
        "created_at": stamp(created),
        "merged_at": stamp(merged) if merged is not None else None,
        "updated_at": stamp(merged if merged is not None else created),
        "labels": [{"name": name} for name in labels],
        "head": {"ref": f"factory/{number}-x", "sha": sha(number, syncs)},
        "base": {"ref": "main"},
    }


def issue(number: int, *, created: float, pull_request: bool = False) -> dict[str, Any]:
    row: dict[str, Any] = {
        "number": number,
        "title": f"issue {number}",
        "html_url": f"https://github.com/acme/widgets/issues/{number}",
        "created_at": stamp(created),
        "state": "open",
        "labels": [{"name": "factory:review"}],
    }
    if pull_request:
        row["pull_request"] = {"url": f"https://api.github.com/pulls/{number}"}
    return row


def marker(number: int, head: str, verdict: str = "approve") -> dict[str, Any]:
    body = (
        f"<!-- widgets-factory-semantic-review-v1:pr-{number}:head-{head}:"
        f"reviewer-123:producer-unknown:verdict-{verdict} -->\n\n"
        "### Factory semantic review\n\nVerdict recorded.\n"
    )
    return {
        "user": {"login": "github-actions[bot]"},
        "author_association": "MEMBER",
        "body": body,
    }


def timeline(*names: str) -> list[dict[str, Any]]:
    return [{"event": "labeled", "label": {"name": name}} for name in names]


def crash_group() -> dict[str, Any]:
    times = [stamp(5), stamp(4), stamp(3)]
    return {
        "fingerprint": "5c0ffee1d00d",
        "kind": "python",
        "fatal": True,
        "script": "factory-work-controller.py",
        "function": "replace_factory_labels",
        "line": 236,
        "exception_type": "UnboundLocalError",
        "message": "cannot access local variable",
        "workflow": "fixed-model-factory-dispatch.yml",
        "workflows": ["fixed-model-factory-dispatch.yml"],
        "count": 3,
        "first_at": times[0],
        "last_at": times[-1],
        "last_run_url": "",
        "times": times,
    }


def published_stats(*groups: dict[str, Any]) -> dict[str, Any]:
    block = {
        "generated_at": stamp(0.1),
        "window_hours": 24,
        "groups": list(groups),
    }
    content = base64.b64encode(json.dumps({"crashes": block}).encode()).decode()
    return {"content": content}


def graphql_pull(
    row: dict[str, Any],
    commits: list[dict[str, Any]],
    comments: list[dict[str, Any]],
    labels: list[str],
) -> dict[str, Any]:
    """One GraphQL PR node. ``commits`` is oldest-first, as GitHub returns it."""
    return {
        "headRefOid": row["head"]["sha"],
        "commits": {
            "totalCount": len(commits),
            "pageInfo": {"hasPreviousPage": False},
            "nodes": [
                {
                    "commit": {
                        "oid": item["sha"],
                        "message": item["commit"]["message"],
                        "parents": {"totalCount": len(item["parents"])},
                    }
                }
                for item in commits
            ],
        },
        "comments": {
            "totalCount": len(comments),
            "pageInfo": {"hasPreviousPage": False},
            "nodes": [
                {
                    "body": item["body"],
                    # GitHub's GraphQL spells the Actions bot without [bot];
                    # the service normalizes it back to the policy's login.
                    "author": {
                        "login": (
                            "github-actions"
                            if item["user"]["login"] == "github-actions[bot]"
                            else item["user"]["login"]
                        )
                    },
                    "authorAssociation": item["author_association"],
                }
                for item in comments
            ],
        },
        "timelineItems": {
            "totalCount": len(labels),
            "pageInfo": {"hasPreviousPage": False},
            "nodes": [{"label": {"name": name}} for name in labels],
        },
    }


def merged_routes(fake: FakeGitHub) -> None:
    rows = [
        pull(103, created=10, merged=1, syncs=0),
        pull(102, created=30, merged=2, syncs=2),
        pull(101, created=20, merged=4, syncs=1),
    ]
    fake.routes[r"pulls\?state=closed"] = list(reversed(rows))
    fake.routes[r"pulls\?state=open"] = [pull(201, created=60, merged=None)]
    fake.routes[r"issues\?state=open"] = [
        issue(900, created=100),
        issue(201, created=60, pull_request=True),
    ]
    fake.routes[r"rate_limit"] = {
        "resources": {"core": {"limit": 5000, "remaining": 4000, "used": 1000, "reset": 0}}
    }
    fake.routes[r"contents/factory-stats\.json"] = published_stats(crash_group())
    commits = {
        101: [commit(101, 0), commit(101, 1, merge=True)],
        102: [commit(102, 0), commit(102, 1, merge=True), commit(102, 2, merge=True)],
        103: [commit(103, 0)],
    }
    comments = {
        101: [marker(101, sha(101, 0))],
        102: [marker(102, sha(102, 0))],
        103: [marker(103, sha(103, 0))],
    }
    labels = {
        101: [MERGE_CONFLICT],
        102: [MERGE_CONFLICT, MERGE_CONFLICT, "factory:ready", MERGE_CONFLICT],
        103: ["factory:review"],
    }
    for row in rows:
        number = row["number"]
        fake.routes[f"pulls/{number}/commits"] = commits[number]
        fake.routes[f"issues/{number}/comments"] = comments[number]
        fake.routes[f"issues/{number}/timeline"] = timeline(*labels[number])
    fake.routes[r"graphql"] = {
        "data": {
            "repository": {
                "oldestPulls": {
                    "nodes": [
                        {
                            "number": 201,
                            "title": "factory change 201",
                            "createdAt": stamp(60),
                            "url": "https://github.com/acme/widgets/pull/201",
                            "headRefName": "factory/201-x",
                            "labels": {"nodes": [{"name": "factory:review"}]},
                        }
                    ]
                },
                "oldestIssues": {
                    "nodes": [
                        {
                            "number": 900,
                            "title": "issue 900",
                            "createdAt": stamp(100),
                            "url": "https://github.com/acme/widgets/issues/900",
                            "labels": {"nodes": [{"name": "factory:review"}]},
                        }
                    ]
                },
                **{
                    f"pr{index}": graphql_pull(
                        row, commits[row["number"]], comments[row["number"]], labels[row["number"]]
                    )
                    for index, row in enumerate(rows)
                },
            }
        }
    }


def metric(data: dict[str, Any], key: str) -> dict[str, Any]:
    return next(row for row in data["metrics"] if row["key"] == key)


def graphql_detail(
    commits: list[dict[str, Any]], approvals: tuple[str, ...], head: str
) -> scorecard_detail.Detail:
    row: dict[str, Any] = {"number": 1, "title": "order fixture", "head": {"sha": head}}
    comments = [marker(1, approved) for approved in approvals]
    return scorecard_detail._detail_from_graphql(row, graphql_pull(row, commits, comments, []))


@pytest.mark.parametrize(
    ("approved", "length", "expected"),
    [
        ((0,), 2, True),  # approved authored commit, then a main-sync merge
        ((0,), 3, False),  # an authored commit after the approval
        ((1,), 2, False),  # approved at the final head
        ((), 2, False),  # no approval at all
    ],
    ids=("no-op-sync", "authored-after-approval", "approval-at-head", "no-approval"),
)
def test_invalidated_walks_oldest_first_as_github_returns_commits(
    approved: tuple[int, ...], length: int, expected: bool
) -> None:
    # GitHub's commits connection (GraphQL `last:` and REST `pulls/N/commits`)
    # is oldest-first; feeding the same order must make the proxy count only a
    # sync-only gap. A future reversal of these nodes fails this test.
    commits = [commit(1, 0), commit(1, 1, merge=True), commit(1, 2)][:length]
    head = commits[-1]["sha"]
    found = graphql_detail(commits, tuple(commits[index]["sha"] for index in approved), head)
    assert found.invalidated is expected
    assert found.syncs == 1


def test_every_metric_is_computed_from_the_fixture(fake: FakeGitHub) -> None:
    merged_routes(fake)
    code, out = invoke(["scorecard", "--json"])
    assert code == 0
    data = json.loads(out)
    assert data["command"] == "scorecard"
    assert data["window"] == "24h" and data["window_hours"] == 24
    assert data["merged_in_window"] == 3 and data["detail_sample"] == 3

    merge = metric(data, "time_to_merge")
    assert merge["known"] is True
    assert merge["data"] == {"count": 3, "median_hours": 16.0, "p90_hours": 28.0}
    assert merge["value"] == "16.0h / 28.0h"

    oldest_pull = metric(data, "oldest_open_pull")
    assert oldest_pull["data"]["number"] == 201
    assert oldest_pull["data"]["stage"] == "factory:review"
    assert oldest_pull["value"].startswith("#201 · 2.5d")

    oldest_issue = metric(data, "oldest_open_issue")
    assert oldest_issue["data"]["number"] == 900

    syncs = metric(data, "sync_rounds")
    assert syncs["data"]["median"] == 1.0 and syncs["data"]["worst"] == 2
    assert syncs["data"]["worst_pr"] == 102

    approvals = metric(data, "approval_invalidations")
    assert sorted(approvals["data"]["prs"]) == [101, 102]
    assert approvals["data"]["unknown"] == 0

    repairs = metric(data, "collision_repairs")
    assert repairs["data"]["total"] == 4 and repairs["data"]["worst"] == 3
    assert repairs["data"]["per_pr"] == 1.33

    crashes = metric(data, "crashes")
    assert crashes["data"]["groups"] == 1 and crashes["data"]["crashes"] == 3
    assert crashes["data"]["dispatcher_groups"] == 1
    assert crashes["data"]["dispatcher_crashes"] == 3

    quota = metric(data, "quota_exhaustion")
    assert quota["known"] is False and "not yet instrumented" in quota["value"]


def test_the_human_table_states_each_window_and_method(fake: FakeGitHub) -> None:
    merged_routes(fake)
    code, out = invoke(["scorecard"])
    assert code == 0
    assert "Factory scorecard, last 24h" in out
    for label in (
        "Time to merge (median / p90)",
        "Oldest open PR",
        "Re-merge rounds per PR",
        "Approvals invalidated by a no-op sync",
        "Collision repairs per merged change",
        "Dispatcher crashes (fingerprints / occurrences)",
        "Quota exhaustion events",
    ):
        assert label in out
    assert "created→merged" in out and "not yet instrumented" in out
    assert "1 factory PR(s)" not in out


def test_missing_data_is_unknown_never_zero(fake: FakeGitHub) -> None:
    fake.routes[r"pulls\?state=closed"] = []
    fake.routes[r"pulls\?state=open"] = []
    fake.routes[r"issues\?state=open"] = []
    code, out = invoke(["scorecard", "--json"])
    assert code == 0
    data = json.loads(out)
    assert data["merged_in_window"] == 0 and data["detail_sample"] == 0
    for key in (
        "time_to_merge",
        "sync_rounds",
        "approval_invalidations",
        "collision_repairs",
        "crashes",
        "quota_exhaustion",
    ):
        row = metric(data, key)
        assert row["known"] is False, key
        assert row["value"].startswith("unknown"), key
    for key in ("oldest_open_pull", "oldest_open_issue"):
        assert metric(data, key)["value"] == "none open"


def test_json_has_one_complete_shape_per_metric(fake: FakeGitHub) -> None:
    merged_routes(fake)
    _, out = invoke(["scorecard", "--json", "--since", "7d"])
    data = json.loads(out)
    assert data["window"] == "7d" and data["window_hours"] == 168
    assert isinstance(data["notes"], list)
    for row in data["metrics"]:
        assert set(row) == {
            "key",
            "label",
            "value",
            "window",
            "method",
            "brief",
            "known",
            "data",
        }
        assert row["window"] and row["brief"] and row["method"]
        assert isinstance(row["known"], bool)


def test_one_unreadable_pr_is_unknown_without_failing_the_scorecard(fake: FakeGitHub) -> None:
    merged_routes(fake)
    response = json.loads(json.dumps(fake.routes[r"graphql"]))
    response["data"]["repository"]["pr1"] = {}
    fake.routes[r"graphql"] = response
    code, out = invoke(["scorecard", "--json"])
    assert code == 0
    data = json.loads(out)
    approvals = metric(data, "approval_invalidations")
    assert approvals["data"]["unknown"] == 1
    assert "unknown" in approvals["value"]
    assert any("Per-PR reads failed for 1 sampled PR" in note for note in data["notes"])


def test_the_rest_fallback_keeps_the_scorecard_working(fake: FakeGitHub) -> None:
    merged_routes(fake)
    fake.routes[r"graphql"] = {}
    code, out = invoke(["scorecard", "--json"])
    assert code == 0
    data = json.loads(out)
    assert data["detail_sample"] == 3
    assert metric(data, "sync_rounds")["data"]["worst"] == 2
    assert fake.calls and any("pulls/101/commits" in word for call in fake.calls for word in call)


def test_batched_graphql_reads_replace_per_pr_reads(fake: FakeGitHub) -> None:
    merged_routes(fake)
    code, _ = invoke(["scorecard", "--json"])
    assert code == 0
    graphql = [call for call in fake.calls if "graphql" in call]
    rest = [call for call in fake.calls if any("pulls/101/commits" in word for word in call)]
    assert len(graphql) == 2 and not rest


def test_low_quota_shrinks_the_depth_sample_instead_of_crashing(fake: FakeGitHub) -> None:
    merged_routes(fake)
    fake.routes[r"rate_limit"] = {
        "resources": {"core": {"limit": 5000, "remaining": 5, "used": 4995, "reset": 0}}
    }
    code, out = invoke(["scorecard", "--json"])
    assert code == 0
    data = json.loads(out)
    assert data["detail_sample"] == 0
    assert metric(data, "sync_rounds")["known"] is False
    assert any("Low GitHub REST quota" in note for note in data["notes"])
    assert not [call for call in fake.calls if any("/commits" in word for word in call)]


def test_help_defines_every_metric(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        baste.main(["scorecard", "--help"])
    text = capsys.readouterr().out
    for phrase in (
        "Time to merge (median / p90)",
        "Oldest open PR (now)",
        "Oldest open issue (now)",
        "Re-merge rounds per PR",
        "Approvals invalidated by a no-op sync",
        "Collision repairs per merged change",
        "Dispatcher crashes (fingerprints / occurrences)",
        "Quota exhaustion events",
        "proxy",
        "bounded",
        "unknown",
    ):
        assert phrase in text, phrase
    assert command.HELP.splitlines()[0] in text
