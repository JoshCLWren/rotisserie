"""The label doctor settles duplicate, needs-split and gate-rejected labels from what it reads."""

from __future__ import annotations

import importlib
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import pytest

from test_label_claims import NOW, snapshot  # type: ignore[import-not-found]
from test_label_doctor_parked import HEAD, Hub, repair  # type: ignore[import-not-found]

from rotisserie.factory_console import runtime
from rotisserie.factory_console.github import GitHub
from rotisserie.factory_console.service import labels

DUPLICATE = "factory:duplicate"
NEEDS_SPLIT = "factory:needs-split"
GATE_REJECTED = "factory:gate-rejected"
BOT = {"login": "github-actions[bot]", "type": "Bot"}


def rejected_marker(pr: int, head: str) -> str:
    prefix = runtime.module("factory_adopter").MARKER_PREFIX
    return f"<!-- {prefix}-factory-acceptance-rejected-v1:pr-{pr}:head-{head} -->"


def pull(number: int, body: str, head: str = HEAD, *labels: str) -> dict[str, Any]:
    return {
        "number": number,
        "title": "t",
        "body": body,
        "head": {"sha": head, "ref": f"local/{number}"},
        "labels": [{"name": n} for n in ("factory", *labels)],
    }


def github_with(prs: dict[int, set[str]], pulls: list[dict[str, Any]]) -> Hub:
    class ComparisonHub(Hub):  # type: ignore[misc]
        def repo_api(self, route: str) -> Any:
            if route.startswith("compare/"):
                return {"files": []}  # No implementation evidence.
            return super().repo_api(route)

    github = ComparisonHub(
        {n: {"factory", "factory:unowned", "factory:review", *names} for n, names in prs.items()}
    )
    for number in prs:
        github.kinds[number] = "pr"
    github.pulls = pulls
    github.search_hits = []
    return github


def test_the_doctor_does_not_label_two_prs_for_one_issue_without_scope_proof() -> None:
    github = github_with(
        {5768: set(), 5775: set()},
        [pull(5768, "Part of #5695."), pull(5775, "Part of #5695.")],
    )
    github.items[5695] = {"factory"}
    github.bodies[5695] = "One parent issue."
    for row in github.pulls:
        row["base"] = {"sha": "c" * 40, "ref": "main"}
    repair(github)
    assert not any(name == DUPLICATE for _, _, name in github.writes)


def test_the_doctor_drops_duplicate_when_one_pr_is_left() -> None:
    github = github_with({5775: {DUPLICATE}}, [pull(5775, "Part of #5695.", HEAD, DUPLICATE)])
    repair(github)
    assert ("remove", 5775, DUPLICATE) in github.writes


def test_the_doctor_sets_and_clears_needs_split_on_issues() -> None:
    github = github_with({}, [])
    github.items[4335] = {"factory", "factory:unowned"}
    github.items[7] = {"factory", "factory:unowned", NEEDS_SPLIT}
    github.bodies = {4335: "x" * 25_713, 7: "A small task."}
    repair(github)
    assert ("add", 4335, NEEDS_SPLIT) in github.writes
    assert ("remove", 7, NEEDS_SPLIT) in github.writes


def test_the_doctor_drops_gate_rejected_after_a_new_head() -> None:
    github = github_with({12: {GATE_REJECTED}}, [pull(12, "Closes #1.", "e" * 40, GATE_REJECTED)])
    github.comments[12] = [{"user": BOT, "body": rejected_marker(12, HEAD)}]
    repair(github)
    assert ("remove", 12, GATE_REJECTED) in github.writes


def test_the_doctor_keeps_gate_rejected_at_the_rejected_head() -> None:
    github = github_with({12: {GATE_REJECTED}}, [pull(12, "Closes #1.", HEAD, GATE_REJECTED)])
    github.comments[12] = [{"user": BOT, "body": rejected_marker(12, HEAD)}]
    repair(github)
    assert ("remove", 12, GATE_REJECTED) not in github.writes


def test_the_doctor_drops_incident_work_when_no_incident_runs() -> None:
    github = github_with({41: {"factory:incident-work"}}, [pull(41, "Closes #40.", HEAD)])
    github.items[40] = {"factory", "factory:incident-work"}
    repair(github)
    assert ("remove", 41, "factory:incident-work") in github.writes
    assert ("remove", 40, "factory:incident-work") in github.writes


class ReadyHub(Hub):  # type: ignore[misc]
    def __init__(self, *, required: str = "", changed: bool = False) -> None:
        super().__init__({9: {"factory", "factory:unowned", "factory:ready"}})
        self.kinds[9] = "pr"
        self.labels_9 = ["factory", "factory:unowned", "factory:ready"]
        self.pulls = [
            {
                "number": 9,
                "title": "Cards",
                "head": {"sha": HEAD, "ref": "local/9"},
                "labels": [{"name": name} for name in self.labels_9],
            }
        ]
        self.reviews: list[dict[str, Any]] = (
            [
                {
                    "user": {"login": "reviewer"},
                    "commit_id": HEAD,
                    "state": "CHANGES_REQUESTED",
                }
            ]
            if changed
            else []
        )
        self.required = [{"state": required}] if required else []

    def repo_api(self, route: str) -> Any:
        if route.startswith("pulls/9/reviews"):
            return self.reviews
        if route.startswith("compare/"):
            return {"files": []}
        return super().repo_api(route)

    def gh(self, *args: str, **kwargs: Any) -> str:
        if args[:2] == ("pr", "checks"):
            return json.dumps(self.required)
        found: str = super().gh(*args, **kwargs)
        return found


def test_the_doctor_reports_and_repairs_a_ready_pr_with_a_failed_required_check() -> None:
    github = ReadyHub(required="FAILURE")
    report, _plans = labels.audit(cast(GitHub, github), now=NOW, snapshot=snapshot())
    change = next(row for row in report.items if row["target"] == "pr:9")
    assert "factory:ready" in cast(list[str], change["remove"])
    assert "factory:ci" in cast(list[str], change["add"])
    labels.repair(cast(GitHub, github), now=NOW, snapshot=snapshot())
    assert ("remove", 9, "factory:ready") in github.writes
    assert ("add", 9, "factory:ci") in github.writes


def test_the_doctor_reports_and_repairs_a_ready_pr_with_changes_requested() -> None:
    github = ReadyHub(changed=True)
    report, _plans = labels.audit(cast(GitHub, github), now=NOW, snapshot=snapshot())
    change = next(row for row in report.items if row["target"] == "pr:9")
    assert "factory:ready" in cast(list[str], change["remove"])
    assert "factory:changes-requested" in cast(list[str], change["add"])
    labels.repair(cast(GitHub, github), now=NOW, snapshot=snapshot())
    assert ("remove", 9, "factory:ready") in github.writes
    assert ("add", 9, "factory:changes-requested") in github.writes


@pytest.fixture
def stage_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    monkeypatch.setenv("FACTORY_STATE_SQLITE", str(tmp_path / "store.db"))
    monkeypatch.delenv("FACTORY_TURSO_URL", raising=False)
    stage = runtime.module("factory_turso_stage")
    core = importlib.import_module("factory_turso_core")
    core.use_store(None)
    yield stage
    core.use_store(None)


def test_a_ready_pr_with_a_failed_required_check_leaves_ready_after_one_pass(
    stage_store: Any,
) -> None:
    github = ReadyHub(required="FAILURE")
    leases = importlib.import_module("factory_turso_leases")
    token = leases.acquire_operation_lease(github.repo, "test", 9)
    assert stage_store.record_stage(github.repo, 9, "factory:ready", token)
    leases.release_operation_lease(github.repo, 9, token, "done")
    labels.repair(cast(GitHub, github), now=NOW, snapshot=snapshot())
    _, stages = stage_store.read_projection_facts(github.repo)
    assert stages[9] == ("factory:ci", "recorded")
