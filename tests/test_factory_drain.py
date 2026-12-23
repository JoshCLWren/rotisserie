"""``baste drain``: the eligibility matrix, the dry-run no-write promise, arming."""

from __future__ import annotations

import contextlib
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_factory_console import (  # type: ignore[import-not-found]
    FakeClock,
    FakeGitHub,
    GitHub,
    GitHubError,
    fake,
    invoke,
)

from rotisserie.factory_console import runtime
from rotisserie.factory_console.github import GitHubTimeoutError
from rotisserie.factory_console.service import drain

__all__ = ["fake"]

HEAD = "a" * 40
OLD_HEAD = "b" * 40
HEAD2 = "c" * 40
REPO = "acme/widgets"
OWNER = "acme"
REVIEWER = "claude-opus-5-5"
NOW = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)


def _clock() -> FakeClock:
    clock = FakeClock()
    clock.current = NOW
    return clock


def node(
    number: int,
    *labels: str,
    head: str = HEAD,
    mergeable: str = "MERGEABLE",
    draft: bool = False,
    checks: str = "SUCCESS",
    created_hours: float = 2,
) -> dict[str, Any]:
    created = (NOW - timedelta(hours=created_hours)).isoformat().replace("+00:00", "Z")
    return {
        "number": number,
        "title": f"Pull request {number}",
        "url": f"https://github.com/{REPO}/pull/{number}",
        "isDraft": draft,
        "createdAt": created,
        "mergeable": mergeable,
        "headRefOid": head,
        "reviewDecision": None,
        "labels": {"nodes": [{"name": name} for name in ("factory", *labels)]},
        "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": checks}}}]},
    }


def graphql(*rows: dict[str, Any]) -> dict[str, Any]:
    return {
        "data": {
            "repository": {
                "pullRequests": {
                    "totalCount": len(rows),
                    "pageInfo": {"hasNextPage": False},
                    "nodes": list(rows),
                }
            }
        }
    }


def pull(
    number: int = 41,
    *,
    head: str = HEAD,
    labels: tuple[str, ...] = ("factory:unowned", "factory:review"),
    mergeable: bool = True,
    state: str = "open",
    draft: bool = False,
    auto_merge: dict[str, Any] | None = None,
) -> dict[str, Any]:
    data: dict[str, Any] = {
        "number": number,
        "title": f"Pull request {number}",
        "state": state,
        "draft": draft,
        "merged": False,
        "mergeable": mergeable,
        "mergeable_state": "clean" if mergeable else "dirty",
        "html_url": f"https://github.com/{REPO}/pull/{number}",
        "head": {"sha": head},
        "base": {"ref": "main", "repo": {"default_branch": "main"}},
        "labels": [{"name": name} for name in labels],
    }
    if auto_merge is not None:
        data["auto_merge"] = auto_merge
    return data


def approval(head: str = HEAD, model: str = REVIEWER) -> dict[str, Any]:
    return {
        "user": {"login": OWNER},
        "author_association": "OWNER",
        "created_at": "2026-12-14T10:00:00Z",
        "body": f"Reviewed at {head}. Looks right.\n\nModel: {model}\nVerdict: approve",
    }


def repair_marker(head: str = HEAD) -> dict[str, Any]:
    runtime.bind_repository(REPO)
    prefix = runtime.module("factory_review_policy").MARKER_PREFIX
    marker = (
        f"<!-- {prefix}-factory-semantic-review-v1:pr-41:head-{head}:"
        "reviewer-1:producer-unknown:verdict-repair -->"
    )
    return {
        "user": {"login": "github-actions[bot]"},
        "author_association": "NONE",
        "created_at": "2026-12-14T11:00:00Z",
        "body": f"### Factory semantic review\n\n{marker}\n\nFix the widget.",
    }


def check(
    name: str,
    *,
    conclusion: str | None = "success",
    status: str = "completed",
    run_id: int = 0,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": run_id or 1,
        "name": name,
        "status": status,
        "conclusion": conclusion,
    }
    if run_id:
        row["details_url"] = f"https://github.com/{REPO}/actions/runs/{run_id}/job/1"
    return row


def routes(
    gh: FakeGitHub,
    number: int = 41,
    *,
    pr: dict[str, Any] | None = None,
    runs: list[dict[str, Any]] | None = None,
    comments: list[dict[str, Any]] | None = None,
    reviews: list[dict[str, Any]] | None = None,
    commits: list[dict[str, Any]] | None = None,
    behind: int | None = 0,
) -> None:
    live = pr if pr is not None else pull(number)
    head = str((live.get("head") or {}).get("sha") or HEAD)
    history = (
        commits
        if commits is not None
        else [{"sha": head, "commit": {"message": "Implementation\n\nModel: gpt-5.2"}}]
    )
    gh.routes[rf"pulls/{number}$"] = {"commits": len(history), **live}
    gh.routes[rf"compare/main\.\.\.{head}"] = {"behind_by": behind} if behind is not None else {}
    gh.routes[rf"commits/{head}/check-runs"] = {"check_runs": runs or []}
    gh.routes[rf"issues/{number}/comments"] = comments or []
    gh.routes[rf"pulls/{number}/reviews"] = reviews or []
    gh.routes[rf"pulls/{number}/commits"] = history
    gh.routes[r"actions/runs\?head_sha"] = {"workflow_runs": []}


def run(*argv: str) -> tuple[int, dict[str, Any]]:
    code, out = invoke(["--json", *argv], clock=_clock())
    return code, json.loads(out)


def one(data: dict[str, Any]) -> dict[str, Any]:
    assert len(data["candidates"]) == 1, data
    row: dict[str, Any] = data["candidates"][0]
    return row


def writes(gh: FakeGitHub) -> list[list[str]]:
    return [
        call
        for call in gh.calls
        if call[:2] in (["pr", "merge"], ["run", "rerun"])
        or (call[:3] == ["api", "--method", "PUT"])
    ]


# The check buckets and labels ------------------------------------------------


def test_check_state_buckets_the_latest_run_per_name() -> None:
    state = drain.check_state(
        [
            check("Lint"),
            check("Rust tests", run_id=77),
            check("Frontend", conclusion="failure"),
            check("Docs", status="in_progress", conclusion=None),
            check("Optional", conclusion="cancelled", run_id=88),
            check("Audit", conclusion="skipped"),
        ]
    )
    assert state.passed == 3
    assert state.failed == ("Frontend",)
    assert state.pending == ("Docs",)
    assert state.cancelled == ("Optional",)
    assert state.rerun_ids == (88,)
    assert state.bucket_text() == "3 pass, 1 wait, 1 cancel, 1 fail"
    assert not state.missing


def test_no_check_run_at_a_head_is_missing_and_needs_a_rerun() -> None:
    state = drain.check_state([])
    assert state.missing and state.rerun
    assert state.bucket_text() == "0 pass, no runs"
    assert drain.CheckState(unknown="checks: unknown (offline)").bucket_text() == "unknown"


def test_armed_labels_replace_stage_and_owner_but_keep_non_factory_labels() -> None:
    runtime.bind_repository(REPO)
    assert drain.armed_labels(
        ["factory", "factory:review", "factory:123", "factory:duplicate", "via:local/x"]
    ) == ("factory", "factory:duplicate", "factory:ready", "factory:unowned", "via:local/x")


def test_owner_and_hold_labels_are_read_in_a_stable_order() -> None:
    assert drain.owner_of(["factory:unowned", "factory:12"]) == "factory:12"
    assert drain.owner_of(["factory:local"]) == "factory:local"
    assert drain.owner_of(["factory:unowned"]) == ""
    assert drain.hold_label(["factory:ready", "factory:migration-wait"]) == "factory:migration-wait"
    assert drain.hold_label(["factory:ready"]) == ""


# The eligibility matrix ------------------------------------------------------


def test_approved_green_pr_is_armable(fake: FakeGitHub) -> None:
    fake.routes["graphql"] = graphql(node(41, "factory:review"))
    routes(
        fake,
        runs=[check("Lint"), check("Rust tests")],
        comments=[approval()],
    )
    code, data = run("drain")
    row = one(data)
    assert code == 0
    assert (row["verdict"], row["verdict_text"]) == (drain.ARM, "ARM")
    assert row["checks"]["bucket_text"] == "2 pass"
    assert data["mode"] == "dry-run"


def test_approval_naming_an_earlier_head_is_skipped(fake: FakeGitHub) -> None:
    fake.routes["graphql"] = graphql(node(41))
    routes(fake, runs=[check("Lint")], comments=[approval(OLD_HEAD)])
    _, data = run("drain")
    row = one(data)
    assert row["verdict_text"] == "SKIP-no-approval"
    assert "no outside approval on the current head" in row["reason"]


def test_standing_repair_verdict_at_the_same_head_is_skipped(fake: FakeGitHub) -> None:
    fake.routes["graphql"] = graphql(node(41))
    routes(fake, runs=[check("Lint")], comments=[approval(), repair_marker()])
    _, data = run("drain")
    row = one(data)
    assert row["verdict_text"] == "SKIP-repair-verdict"
    assert "repair" in row["reason"]


def test_failed_check_is_skipped_and_named(fake: FakeGitHub) -> None:
    fake.routes["graphql"] = graphql(node(41, checks="FAILURE"))
    routes(
        fake, runs=[check("Lint", conclusion="failure"), check("Rust tests")], comments=[approval()]
    )
    _, data = run("drain")
    row = one(data)
    assert row["verdict_text"] == "SKIP-checks-failed"
    assert "Lint" in row["reason"] and row["checks"]["failed"] == ["Lint"]


def test_capped_commit_history_is_not_armable(fake: FakeGitHub) -> None:
    fake.routes[r"graphql"] = graphql(node(41, "factory:unowned", "factory:review"))
    commits = [
        {"sha": f"{i:040x}", "commit": {"message": "Work\n\nModel: gpt-5.2"}} for i in range(1, 250)
    ] + [{"sha": HEAD, "commit": {"message": "Head\n\nModel: gpt-5.2"}}]
    pr = {**pull(41), "commits": 251}
    routes(fake, pr=pr, runs=[check("Lint")], comments=[approval()], commits=commits)
    code, data = run("drain")
    assert code == 0
    assert one(data)["verdict_text"] == "SKIP-no-approval"
    assert writes(fake) == []


def test_pending_checks_are_armable_because_auto_merge_waits(fake: FakeGitHub) -> None:
    fake.routes["graphql"] = graphql(node(41, checks="PENDING"))
    routes(
        fake,
        runs=[check("Lint", status="queued", conclusion=None)],
        comments=[approval()],
    )
    row = one(run("drain")[1])
    assert row["verdict_text"] == "ARM"
    assert "still running" in row["reason"]


def test_stale_base_approved_green_pr_is_skipped_behind_main(fake: FakeGitHub) -> None:
    fake.routes["graphql"] = graphql(node(41, "factory:review"))
    routes(fake, runs=[check("Lint")], comments=[approval()], behind=2)
    row = one(run("drain")[1])
    assert row["verdict_text"] == "SKIP-behind-main"
    assert "2 commit(s) behind main" in row["reason"]


def test_stale_base_pending_or_cancelled_pr_is_not_armed(fake: FakeGitHub) -> None:
    # Containment gates both ARM (pending checks) and RERUN+ARM (cancelled).
    runs = [check("Lint", status="queued", conclusion=None)]
    fake.routes["graphql"] = graphql(node(41, checks="PENDING"))
    routes(fake, runs=runs, comments=[approval()], behind=1)
    assert one(run("drain")[1])["verdict_text"] == "SKIP-behind-main"
    fake.routes["graphql"] = graphql(node(41))
    routes(
        fake,
        runs=[check("Lint", conclusion="cancelled", run_id=77)],
        comments=[approval()],
        behind=3,
    )
    assert one(run("drain")[1])["verdict_text"] == "SKIP-behind-main"


def test_unreadable_containment_is_not_armed(fake: FakeGitHub) -> None:
    fake.routes["graphql"] = graphql(node(41, "factory:review"))
    routes(fake, runs=[check("Lint")], comments=[approval()], behind=None)
    assert one(run("drain")[1])["verdict_text"] == "SKIP-base-unknown"


def test_numeric_owner_is_skipped_unless_included(fake: FakeGitHub) -> None:
    fake.routes["graphql"] = graphql(node(41, "factory:12"))
    routes(fake, runs=[check("Lint")], comments=[approval()])
    row = one(run("drain")[1])
    assert row["verdict_text"] == "SKIP-owned"
    row = one(run("drain", "--include-owned")[1])
    assert row["verdict_text"] == "ARM"


def test_blocked_and_migration_wait_are_skipped(fake: FakeGitHub) -> None:
    fake.routes["graphql"] = graphql(
        node(41, "factory:blocked"), node(42, "factory:migration-wait")
    )
    routes(fake, 41, runs=[check("Lint")], comments=[approval()])
    routes(fake, 42, pr=pull(42), runs=[check("Lint")], comments=[approval()])
    data = run("drain")[1]
    assert [row["verdict_text"] for row in data["candidates"]] == [
        "SKIP-blocked",
        "SKIP-blocked",
    ]


def test_conflicting_or_unresolved_mergeable_state_is_skipped(fake: FakeGitHub) -> None:
    fake.routes["graphql"] = graphql(
        node(41, mergeable="CONFLICTING"), node(42, mergeable="UNKNOWN")
    )
    routes(fake, 41, pr=pull(41, mergeable=False), comments=[approval()])
    routes(fake, 42, pr=pull(42), comments=[approval()])
    data = run("drain")[1]
    assert [row["verdict_text"] for row in data["candidates"]] == [
        "SKIP-conflict",
        "SKIP-mergeable-unknown",
    ]


def test_a_read_that_fails_skips_that_pr_instead_of_hanging(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake.routes["graphql"] = graphql(node(41), node(42, created_hours=1))
    routes(fake, 41, runs=[check("Lint")], comments=[approval()])
    routes(fake, 42, pr=pull(42), runs=[check("Lint")], comments=[approval()])
    original = GitHub.bounded
    calls = {"n": 0}

    @contextlib.contextmanager
    def bounded(self: GitHub, seconds: float) -> Any:
        calls["n"] += 1
        if calls["n"] > 2:
            raise GitHubTimeoutError("GitHub did not answer in time.")
        with original(self, seconds):
            yield

    monkeypatch.setattr(GitHub, "bounded", bounded)
    data = run("drain")[1]
    assert [row["verdict_text"] for row in data["candidates"]] == [
        "SKIP-timeout",
        "SKIP-timeout",
    ]


def test_max_evaluates_only_the_oldest(fake: FakeGitHub) -> None:
    fake.routes["graphql"] = graphql(node(41, created_hours=1), node(42, created_hours=5))
    routes(fake, 41, runs=[check("Lint")], comments=[approval()])
    routes(fake, 42, pr=pull(42, head=HEAD2), runs=[check("Lint")], comments=[approval(HEAD2)])
    data = run("drain", "--max", "1")[1]
    assert [row["pr"] for row in data["candidates"]] == [42]


# The dry run writes nothing, and execute does exactly the two writes ---------


def test_dry_run_makes_no_write_call(fake: FakeGitHub) -> None:
    fake.routes["graphql"] = graphql(node(41), node(42, head=HEAD2, created_hours=1))
    routes(fake, 41, runs=[check("Lint", conclusion="cancelled", run_id=77)], comments=[approval()])
    routes(fake, 42, pr=pull(42, head=HEAD2), runs=[check("Lint")], comments=[approval(HEAD2)])
    code, data = run("drain")
    assert code == 0
    assert [row["verdict_text"] for row in data["candidates"]] == ["RERUN+ARM", "ARM"]
    assert writes(fake) == []
    assert data["actions"] == []


def test_execute_reruns_then_rewrites_labels_and_arms_auto_merge(fake: FakeGitHub) -> None:
    fake.routes["graphql"] = graphql(node(41))
    routes(
        fake,
        pr=pull(41, auto_merge={"merge_method": "squash"}),
        runs=[check("Lint", conclusion="cancelled", run_id=77)],
        comments=[approval()],
    )
    code, data = run("drain", "--execute")
    assert code == 0
    assert data["mode"] == "execute"
    assert [call for call in fake.calls if call[:2] == ["run", "rerun"]] == [
        ["run", "rerun", "77", "--repo", REPO]
    ]
    put = next(call for call in fake.calls if call[:3] == ["api", "--method", "PUT"])
    labels = [item.split("=", 1)[1] for item in put if item.startswith("labels[]=")]
    assert {"factory", "factory:ready", "factory:unowned"} <= set(labels)
    merge = next(call for call in fake.calls if call[:2] == ["pr", "merge"])
    assert "--auto" in merge and "--admin" not in merge
    assert merge[merge.index("--match-head-commit") + 1] == HEAD
    assert data["actions"][0]["ok"] is True
    assert data["actions"][0]["verified"] == "armed auto-merge (squash)"


def test_execute_rerun_fallback_also_names_the_target_repo(fake: FakeGitHub) -> None:
    fake.routes["graphql"] = graphql(node(41))
    routes(
        fake,
        pr=pull(41, auto_merge={"merge_method": "squash"}),
        runs=[],
        comments=[approval()],
    )
    fake.routes[r"actions/runs\?head_sha"] = {
        "workflow_runs": [{"id": 88, "name": "Lint", "conclusion": "cancelled"}]
    }
    code, _ = run("drain", "--execute")
    assert code == 0
    assert [call for call in fake.calls if call[:2] == ["run", "rerun"]] == [
        ["run", "rerun", "88", "--repo", REPO]
    ]


def test_execute_rearms_a_plain_arm_without_a_rerun(fake: FakeGitHub) -> None:
    fake.routes["graphql"] = graphql(node(41))
    routes(
        fake,
        pr=pull(41, auto_merge={"merge_method": "squash"}),
        runs=[check("Lint")],
        comments=[approval()],
    )
    code, _ = run("drain", "--execute")
    assert code == 0
    assert not [call for call in fake.calls if call[:2] == ["run", "rerun"]]
    assert [call for call in fake.calls if call[:2] == ["pr", "merge"]]


def test_execute_continues_after_one_pr_fails(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake.routes["graphql"] = graphql(node(41, created_hours=2), node(42, created_hours=1))
    routes(
        fake, 41, pr=pull(41, auto_merge={"merge_method": "squash"}),
        runs=[check("Lint")], comments=[approval()],
    )  # fmt: skip
    routes(
        fake, 42, pr=pull(42, auto_merge={"merge_method": "squash"}),
        runs=[check("Lint")], comments=[approval()],
    )  # fmt: skip
    original = GitHub.gh

    def gh(self: GitHub, *args: str, **kwargs: Any) -> str:
        if args[:3] == ("pr", "merge", "41"):
            raise GitHubError("auto-merge is disabled for this repository")
        return str(original(self, *args, **kwargs))

    monkeypatch.setattr(GitHub, "gh", gh)
    code, data = run("drain", "--execute")
    assert code == 4
    assert [(row["pr"], row["ok"]) for row in data["actions"]] == [(41, False), (42, True)]
    assert [call for call in fake.calls if call[:2] == ["pr", "merge"]][-1][2] == "42"
