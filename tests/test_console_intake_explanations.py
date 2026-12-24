"""Intake eligibility explanations and blocked targets."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

from rotisserie.factory_console.github import GitHubNotFoundError

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_factory_console import (  # type: ignore[import-not-found]
    FakeGitHub,
    factory_pr,
    fake,
    invoke,
    live_catalog,
    open_issue,
    why_routes,
)

__all__ = ["fake", "live_catalog"]


def test_why_names_every_reason_an_issue_is_skipped(fake: FakeGitHub) -> None:
    issues = [
        open_issue(7, "factory:12", "factory:blocked", body="Depends on #8"),
        open_issue(8),
    ]
    why_routes(fake, issues, [factory_pr(300, 7, "factory:review")])
    code, out = invoke(["why", "7"])
    assert code == 0
    assert "Not picked up automatically" in out
    assert "It is labeled factory:blocked." in out
    assert "Worker 12" in out and "is already on it." in out
    assert "It depends on #8, still open." in out
    assert "Pull request #300 already implements it" in out


def test_why_explains_review_backlog_pressure_with_numbers(fake: FakeGitHub) -> None:
    prs = [factory_pr(300 + n, 900 + n, "factory:review") for n in range(6)]
    why_routes(fake, [open_issue(41, "factory:unowned")], prs)
    code, out = invoke(["--json", "why", "issue:41"])
    data = json.loads(out)
    assert code == 0
    assert data["status"] == "waiting"
    assert data["explanation"]["review_backlog"] == 6
    assert data["explanation"]["review_backlog_limit"] == 6
    assert "FACTORY_REVIEW_BACKLOG_LIMIT" in data["reasons"][0]


def test_why_main_breakage_bypasses_review_backlog_pressure(fake: FakeGitHub) -> None:
    prs = [factory_pr(300 + n, 900 + n, "factory:review") for n in range(6)]
    why_routes(fake, [open_issue(41, "factory:unowned", "main-breakage")], prs)
    code, out = invoke(["--json", "why", "issue:41"])
    assert code == 0
    assert json.loads(out)["status"] == "ready"


def test_why_runs_the_real_rotisserie_intake_decision(fake: FakeGitHub) -> None:
    prs = [factory_pr(300 + n, 900 + n, "factory:review") for n in range(6)]
    issues = [open_issue(41, "factory:unowned"), open_issue(42, "factory:unowned")]
    why_routes(fake, issues, prs, stage="expanded")
    code, out = invoke(["why", "issue:41"])
    assert code == 0
    assert "held back by the factory's limits" in out
    assert "Raise the limit:  baste settings FACTORY_REVIEW_BACKLOG_LIMIT N" in out
    code, out = invoke(["--verbose", "why", "issue:41"])
    assert "intake not-authorized" in out

    why_routes(fake, issues, [], stage="expanded")
    code, out = invoke(["--json", "why", "issue:41"])
    data = json.loads(out)
    assert data["status"] == "ready"
    assert data["explanation"]["intake"] == "authorized"


def test_why_missing_intake_control_admits_nothing_like_the_controller(
    fake: FakeGitHub,
) -> None:
    why_routes(fake, [open_issue(41, "factory:unowned")], stage=None)
    fake.routes["contents/.github/factory-rotisserie-control.json"] = lambda: (_ for _ in ()).throw(
        GitHubNotFoundError("missing")
    )
    code, out = invoke(["why", "issue:41"])
    assert code == 0
    assert "Rotisserie intake admits nothing right now" in out
    assert "factory-rotisserie-control.json is missing" in out


def test_why_without_a_target_summarizes_the_whole_queue(fake: FakeGitHub) -> None:
    issues = [
        open_issue(1, "factory:unowned", title="Ready one"),
        open_issue(2, "factory:blocked"),
        open_issue(3, "factory:blocked"),
        open_issue(4, "epic"),
        open_issue(5, body="<!-- factory-execution:manual-only -->"),
    ]
    why_routes(fake, issues)
    code, out = invoke(["why"])
    assert code == 0
    assert "Open issues (5)" in out
    assert "1 can start now." in out
    assert "#1" in out and "Ready one" in out
    assert re.search(r"2\s+are labeled blocked", out)
    assert re.search(r"1\s+are epics or parent work", out)
    code, out = invoke(["--json", "why"])
    data = json.loads(out)
    assert data["ready"] == [1]
    assert data["not_starting"] == {"blocked": 2, "parent": 1, "manual-only": 1}


def test_why_explains_a_closed_issue(fake: FakeGitHub) -> None:
    why_routes(fake, [])
    fake.routes["issues/77$"] = {"number": 77, "title": "Old", "state": "closed", "labels": []}
    code, out = invoke(["why", "issue:77"])
    assert code == 0
    assert "It is closed." in out
    assert "--force" not in out


def test_review_shows_a_deadlock_and_what_clears_it(fake: FakeGitHub) -> None:
    head = "b" * 40
    fake.routes["pulls/44$"] = {
        "number": 44,
        "head": {"sha": head},
        "labels": [{"name": "factory"}, {"name": "factory:review"}],
    }
    fake.routes["issues/44/comments"] = []
    fake.routes["graphql"] = {
        "data": {
            "repository": {
                "pullRequest": {
                    "reviewThreads": {
                        "nodes": [
                            {
                                "isResolved": False,
                                "isOutdated": False,
                                "path": "src/app.ts",
                                "comments": {
                                    "nodes": [
                                        {
                                            "author": {"login": "greptile-apps"},
                                            "body": "P0: never awaited",
                                            "commit": {"oid": head},
                                            "url": "a",
                                        },
                                        {
                                            "author": {"login": "github-actions"},
                                            "body": f"**Fixed** in `{head}`",
                                            "commit": {"oid": head},
                                            "url": "https://github.com/acme/widgets/pull/44#r1",
                                        },
                                    ]
                                },
                            }
                        ]
                    }
                }
            }
        }
    }
    code, out = invoke(["review", "pr:44"])
    assert code == 0, out
    assert "PR #44 (factory:review)" in out
    assert "Deadlock: PR #44: greptile-apps's thread on src/app.ts" in out
    assert "resolve the thread" in out
    code, out = invoke(["--json", "review", "pr:44"])
    assert json.loads(out)["deadlocks"][0]["kind"] == "answered-thread"
