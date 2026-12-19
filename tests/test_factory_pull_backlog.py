"""The open-PR backlog view: blockers, current-head gate reasons and the window's flow."""

from __future__ import annotations

import io
import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import pytest

from rotisserie.factory_console import runtime
from rotisserie.factory_console.commands import prs as prs_command
from rotisserie.factory_console.github import JSON, GitHub, GitHubError, Obj
from rotisserie.factory_console.service import providers, pull_backlog
from rotisserie.factory_console.ui import Console

REPO = "acme/widgets"
NOW = datetime(2026, 12, 9, 20, 0, tzinfo=UTC)
HEAD = "a" * 40


@dataclass
class Fake:
    """Scripted ``gh api`` responses keyed by regex; records every call."""

    routes: dict[str, JSON | Callable[[list[str]], JSON]] = field(default_factory=dict)
    calls: list[list[str]] = field(default_factory=list)

    def __call__(self, github: GitHub, args: Sequence[str], *, stdin: str | None = None) -> str:
        argv = list(args)
        self.calls.append(argv)
        if argv[0] != "api":
            return ""
        path = next(
            item
            for index, item in enumerate(argv[1:], start=1)
            if not item.startswith("-") and argv[index - 1] not in ("-f", "--method")
        )
        method = argv[argv.index("--method") + 1] if "--method" in argv else "GET"
        for pattern, value in self.routes.items():
            verb, _, regex = pattern.partition(" ") if " " in pattern else ("GET", "", pattern)
            if verb == method and re.search(regex, path):
                found = value(argv) if callable(value) else value
                return json.dumps(found)
        return json.dumps([] if method == "GET" and "/comments" in path else {})


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> Fake:
    found = Fake()
    monkeypatch.setattr(GitHub, "_run", lambda self, args, stdin=None: found(self, args))
    return found


def node(
    number: int,
    labels: Sequence[str],
    *,
    mergeable: str = "MERGEABLE",
    checks: str = "SUCCESS",
    age_hours: float = 3,
    decision: str | None = None,
    reviews: Sequence[tuple[str, str] | tuple[str, str, str | None]] = (),
    reviews_truncated: bool = False,
) -> Obj:
    created = (NOW - timedelta(hours=age_hours)).isoformat().replace("+00:00", "Z")

    def review_row(entry: tuple[str, str] | tuple[str, str, str | None]) -> Obj:
        state, oid, *rest = entry
        author = rest[0] if rest else "reviewer"
        return {
            "state": state,
            "commit": {"oid": oid},
            "author": {"login": author} if author is not None else None,
        }

    return {
        "number": number,
        "title": f"Pull request {number}",
        "url": f"https://github.com/{REPO}/pull/{number}",
        "isDraft": False,
        "createdAt": created,
        "mergeable": mergeable,
        "headRefOid": HEAD,
        "reviewDecision": decision,
        "reviews": {
            "pageInfo": {"hasPreviousPage": reviews_truncated},
            "nodes": [review_row(entry) for entry in reviews],
        },
        "labels": {"nodes": [{"name": name} for name in labels]},
        "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": checks}}}]},
    }


def graphql(*rows: Obj, created: int = 0, merged: int = 0, closed: int = 0) -> JSON:
    return {
        "data": {
            "repository": {
                "pullRequests": {
                    "totalCount": len(rows),
                    "pageInfo": {"hasNextPage": False},
                    "nodes": list(rows),
                }
            },
            "created": {"issueCount": created},
            "merged": {"issueCount": merged},
            "closed": {"issueCount": closed},
        }
    }


def query_of(argv: list[str]) -> str:
    return next(arg[len("query=") :] for arg in argv if arg.startswith("query="))


def stub_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        providers,
        "repository_variables",
        lambda github: {
            "FACTORY_PR_WIP_LIMIT": "10000",
            "FACTORY_REVIEW_BACKLOG_LIMIT": "10000",
            "FACTORY_ENTRY_CAP": "100000",
        },
    )


def test_blocker_precedence_stops_at_the_first_thing_that_blocks_a_merge() -> None:
    assert (
        pull_backlog.blocker_of(
            {"factory:merge-conflict", "factory:gate-rejected"}, "CONFLICTING", "SUCCESS"
        )
        == "merge-conflict"
    )
    assert (
        pull_backlog.blocker_of({"factory:gate-rejected", "factory:review"}, "MERGEABLE", "SUCCESS")
        == "gate-rejected"
    )
    assert (
        pull_backlog.blocker_of({"factory:changes-requested"}, "MERGEABLE", "FAILURE")
        == "changes-requested"
    )
    assert pull_backlog.blocker_of(set(), "MERGEABLE", "FAILURE") == "checks-failing"
    assert pull_backlog.blocker_of({"factory:ready"}, "MERGEABLE", "SUCCESS") == "ready"
    assert pull_backlog.blocker_of({"factory:review"}, "MERGEABLE", "SUCCESS") == "review"
    assert pull_backlog.blocker_of(set(), "MERGEABLE", "SUCCESS") == "unowned"


def test_leased_pr_counts_owner_labels_like_the_work_policy() -> None:
    """The console must count the same leases FACTORY_PR_WIP_LIMIT gates."""
    assert pull_backlog.leased_pr({"factory", "factory:review", "factory:1234"})
    assert not pull_backlog.leased_pr({"factory", "factory:review"})
    assert not pull_backlog.leased_pr({"factory:ready", "factory:1234"})
    assert not pull_backlog.leased_pr({"factory:parked", "factory:1234"})
    assert not pull_backlog.leased_pr({"factory:unowned", "factory:1234"})


def test_notes_flag_a_growing_backlog_without_prescribing_limit_values() -> None:
    loose = {
        "FACTORY_PR_WIP_LIMIT": {"value": 10000, "default": 8},
        "FACTORY_REVIEW_BACKLOG_LIMIT": {"value": 10000, "default": 6},
        "FACTORY_ENTRY_CAP": {"value": 100000, "default": 6},
    }
    found = pull_backlog.notes_for(loose, 20, 30, 10, 5)
    assert not any("limit is" in note for note in found)
    assert any("more pull requests entered than left" in note for note in found)

    healthy = {
        "FACTORY_PR_WIP_LIMIT": {"value": 8, "default": 8},
        "FACTORY_REVIEW_BACKLOG_LIMIT": {"value": 6, "default": 6},
        "FACTORY_ENTRY_CAP": {"value": 6, "default": 6},
    }
    assert pull_backlog.notes_for(healthy, 8, 10, 10, 0) == ()


def test_gate_reason_reads_the_newest_rejection_at_the_current_head(fake: Fake) -> None:
    runtime.bind_repository(REPO)
    marker = "widgets-factory-acceptance-rejected-v1"
    old = "b" * 40
    fake.routes[r"issues/6466/comments"] = [
        {
            "body": f"<!-- {marker}:pr-6466:head-{old} -->\n"
            "Approval rejected: an old reason at an old head"
        },
        {
            "body": f"<!-- {marker}:pr-6466:head-{HEAD} -->\n\n### Factory semantic review\n"
            "Approval rejected: issue acceptance evidence incomplete: A1: name the test/check"
        },
    ]
    reason, count = pull_backlog.gate_reason(GitHub(REPO), 6466, HEAD)
    assert reason == "issue acceptance evidence incomplete: A1: name the test/check"
    assert count == 1


def test_classify_rows_without_github_adds_no_gate_comment_reads(fake: Fake) -> None:
    runtime.bind_repository(REPO)
    pulls = pull_backlog.classify_rows(
        [node(6466, ["factory:review", "factory:gate-rejected"], age_hours=8)], now=NOW
    )
    assert pulls[0].blocker == "gate-rejected" and pulls[0].gate_reason == ""
    assert pulls[0].blocker_text == pull_backlog.BLOCKER_TEXT["gate-rejected"]
    assert fake.calls == []


def test_read_groups_pulls_by_blocker_and_counts_the_window(
    fake: Fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime.bind_repository(REPO)
    marker = "widgets-factory-acceptance-rejected-v1"
    rows = [
        node(6377, ["factory:review", "factory:parked"], mergeable="CONFLICTING", age_hours=48),
        node(6466, ["factory:review", "factory:gate-rejected"], age_hours=8),
        node(6557, ["factory:changes-requested"], age_hours=4),
        node(6560, ["factory:review"], checks="FAILURE", age_hours=2),
        node(6553, ["factory:review", "factory:1234"], age_hours=1),
        node(6551, [], age_hours=0.5),
    ]

    def batched(argv: list[str]) -> JSON:
        if "issueCount" in query_of(argv):
            return graphql(*rows, created=12, merged=5, closed=3)
        return {
            "data": {
                "repository": {
                    "pr6466": {
                        "comments": {
                            "nodes": [
                                {
                                    "body": f"<!-- {marker}:pr-6466:head-{HEAD} -->\n"
                                    "Approval rejected: the criterion cites a file "
                                    "this PR does not change"
                                }
                            ]
                        }
                    }
                }
            }
        }

    fake.routes["graphql"] = batched
    stub_variables(monkeypatch)

    backlog = pull_backlog.read(GitHub(REPO), now=NOW, since=NOW - timedelta(hours=24))

    assert [pull.number for pull in backlog.pulls][:3] == [6377, 6466, 6557]
    assert backlog.by_blocker == {
        "merge-conflict": 1,
        "gate-rejected": 1,
        "changes-requested": 1,
        "checks-failing": 1,
        "review": 1,
        "unowned": 1,
    }
    assert backlog.created == 12 and backlog.merged == 5 and backlog.closed == 3
    assert backlog.leased == 1
    assert backlog.completion_backlog == 5
    assert backlog.pulls[1].gate_reason == ("the criterion cites a file this PR does not change")
    assert backlog.pulls[1].gate_rejections == 1
    data = backlog.to_dict()
    assert data["leased"] == 1 and data["completion_backlog"] == 5
    assert data["open"] == 6 and data["net_open"] == 4
    assert not any("limit is" in note for note in backlog.notes)
    # Batched: before, this read cost 1 GraphQL open list + 3 REST searches +
    # 1 REST comment read = 5 calls (variables stubbed). Now the counts ride
    # the open-list request and the gate comments take one aliased request.
    assert len(fake.calls) == 2
    assert all("graphql" in call for call in fake.calls)
    assert not any(
        "search/issues" in arg or "/comments?" in arg for call in fake.calls for arg in call
    )
    queries = [query_of(call) for call in fake.calls]
    assert "issueCount" in queries[0] and "pullRequests" in queries[0]
    assert "pr6466: pullRequest(number: 6466)" in queries[1]
    assert "comments(first: 100)" in queries[1]


def test_read_without_gate_rejected_prs_costs_one_graphql_request(
    fake: Fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime.bind_repository(REPO)
    rows = [node(11, ["factory:review"], age_hours=2), node(12, ["factory:ready"], age_hours=1)]
    fake.routes["graphql"] = lambda argv: graphql(*rows, created=2, merged=1, closed=0)
    stub_variables(monkeypatch)

    backlog = pull_backlog.read(GitHub(REPO), now=NOW, since=NOW - timedelta(hours=24))

    # Before batching: 1 GraphQL open list + 3 REST search counts = 4 calls.
    assert len(fake.calls) == 1
    assert (backlog.created, backlog.merged, backlog.closed) == (2, 1, 0)
    assert [pull.number for pull in backlog.pulls] == [12, 11]
    assert all(pull.gate_reason == "" and pull.gate_rejections == 0 for pull in backlog.pulls)


def test_gate_batch_failure_falls_back_to_the_per_pr_rest_read(
    fake: Fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime.bind_repository(REPO)
    marker = "widgets-factory-acceptance-rejected-v1"
    rows = [node(6466, ["factory:review", "factory:gate-rejected"], age_hours=8)]

    def batched(argv: list[str]) -> JSON:
        if "issueCount" in query_of(argv):
            return graphql(*rows, created=1, merged=0, closed=0)
        raise GitHubError("GraphQL refused the comment batch")

    fake.routes["graphql"] = batched
    fake.routes[r"issues/6466/comments"] = [
        {
            "body": f"<!-- {marker}:pr-6466:head-{HEAD} -->\n"
            "Approval rejected: restored by the REST fallback"
        }
    ]
    stub_variables(monkeypatch)

    backlog = pull_backlog.read(GitHub(REPO), now=NOW, since=NOW - timedelta(hours=24))

    assert backlog.pulls[0].gate_reason == "restored by the REST fallback"
    assert backlog.pulls[0].gate_rejections == 1
    # Open list, refused batch, then the one per-PR REST comment read.
    assert len(fake.calls) == 3
    assert any("/comments?" in arg for arg in fake.calls[-1])


def test_gate_reasons_chunks_comment_batches(fake: Fake) -> None:
    runtime.bind_repository(REPO)

    def batched(argv: list[str]) -> JSON:
        numbers = [int(n) for n in re.findall(r"pr(\d+): pullRequest", query_of(argv))]
        return {
            "data": {
                "repository": {
                    f"pr{number}": {"comments": {"nodes": [{"body": "plain comment"}]}}
                    for number in numbers
                }
            }
        }

    fake.routes["graphql"] = batched
    targets = [(1000 + index, HEAD) for index in range(11)]

    found = pull_backlog.gate_reasons(GitHub(REPO), targets)

    assert set(found) == {number for number, _ in targets}
    assert all(reason == ("", 0) for reason in found.values())
    # 11 PRs at 10 per request: two GraphQL calls instead of eleven REST reads.
    assert len(fake.calls) == 2


OLD_HEAD = "b" * 40


def test_approval_state_is_proven_against_the_current_head() -> None:
    """Approval on the current commit only: an older head's approval never counts as ``yes``."""
    pulls = pull_backlog.classify_rows(
        [
            node(
                1,
                ["factory:ready"],
                decision="APPROVED",
                reviews=[("APPROVED", OLD_HEAD), ("APPROVED", HEAD)],
            ),
            node(2, ["factory:ready"], decision="APPROVED", reviews=[("APPROVED", OLD_HEAD)]),
            node(3, ["factory:review"]),
            node(
                4,
                ["factory:changes-requested"],
                decision="CHANGES_REQUESTED",
                reviews=[("CHANGES_REQUESTED", HEAD)],
            ),
            # The author's latest review sits on the old head, so the earlier
            # head approval was superseded even though GitHub still approves.
            node(
                5,
                ["factory:ready"],
                decision="APPROVED",
                reviews=[("APPROVED", HEAD), ("APPROVED", OLD_HEAD)],
            ),
            # Ghost (unattributable) authors share one supersession key: the
            # later ghost DISMISSED supersedes the earlier ghost approval.
            node(
                6,
                ["factory:ready"],
                decision="APPROVED",
                reviews=[("APPROVED", HEAD, None), ("DISMISSED", HEAD, None)],
            ),
            # A truncated window can hide an older changes-requested review,
            # so an in-window approval at head proves nothing: "" (unknown).
            node(
                7,
                ["factory:ready"],
                decision="APPROVED",
                reviews=[("APPROVED", HEAD)],
                reviews_truncated=True,
            ),
            # ...but a CHANGES_REQUESTED decision still short-circuits.
            node(
                8,
                ["factory:changes-requested"],
                decision="CHANGES_REQUESTED",
                reviews=[("CHANGES_REQUESTED", HEAD)],
                reviews_truncated=True,
            ),
            # APPROVED decision with no fetched review nodes proves nothing.
            node(9, ["factory:ready"], decision="APPROVED"),
        ],
        now=NOW,
    )
    by_number = {pull.number: pull.approval_state for pull in pulls}
    assert by_number == {
        1: "yes",
        2: "none-at-head",
        3: "none-at-head",
        4: "changes-requested",
        5: "none-at-head",
        6: "none-at-head",
        7: "",
        8: "changes-requested",
        9: "",
    }
    # The additive JSON field carries the same values per pull.
    data = {row["number"]: row["approval_state"] for row in (pull.to_dict() for pull in pulls)}
    assert data == by_number


def test_approval_state_does_not_claim_a_head_without_review_commits() -> None:
    """An APPROVED decision alone cannot prove approval at the current head.

    Both shapes stay "": no ``reviews`` mapping at all, and a mapping whose
    ``nodes`` are missing/empty (the empty-nodes case is also row 9 above).
    """
    row = node(1, ["factory:ready"], decision="APPROVED")
    del row["reviews"]
    assert pull_backlog.approval_state(row, HEAD) == ""
    row = node(1, ["factory:ready"], decision="APPROVED")
    row["reviews"] = {"pageInfo": {"hasPreviousPage": False}}
    assert pull_backlog.approval_state(row, HEAD) == ""


def test_ready_review_and_changes_requested_rows_carry_the_approval_token() -> None:
    pulls = pull_backlog.classify_rows(
        [
            node(1, ["factory:ready"], decision="APPROVED", reviews=[("APPROVED", HEAD)]),
            node(2, ["factory:ready"], decision="APPROVED", reviews=[("APPROVED", OLD_HEAD)]),
            node(3, ["factory:review"]),
            node(
                4,
                ["factory:changes-requested"],
                decision="CHANGES_REQUESTED",
                reviews=[("CHANGES_REQUESTED", HEAD)],
            ),
            # Unowned rows stay unchanged in text even though JSON still
            # carries their approval_state.
            node(5, [], decision="APPROVED", reviews=[("APPROVED", HEAD)]),
        ],
        now=NOW,
    )
    backlog = pull_backlog.Backlog(
        pulls=pulls,
        window_hours=24,
        created=0,
        merged=0,
        closed=0,
        limits={
            "FACTORY_PR_WIP_LIMIT": {"value": 100, "default": 8},
            "FACTORY_REVIEW_BACKLOG_LIMIT": {"value": 100, "default": 6},
            "FACTORY_ENTRY_CAP": {"value": 100, "default": 6},
        },
        notes=(),
    )
    stream = io.StringIO()
    prs_command._show_backlog(Console(stream), backlog)
    lines = {line.split()[1]: line for line in stream.getvalue().splitlines() if "#" in line}
    assert "approval:yes" in lines["#1"]
    assert "approval:none-at-head" in lines["#2"]
    assert "approval:none-at-head" in lines["#3"]
    assert "approval:changes-requested" in lines["#4"]
    assert "approval:" not in lines["#5"]
    assert all("approval_state" in pull.to_dict() for pull in pulls)
