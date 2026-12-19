"""Focused tests for deterministic-first selection and selective Jev recovery."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

SCRIPTS = Path(__file__).resolve().parents[1] / ".github" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "fixed-model-factory-dispatch.yml"
HEAD = "a" * 40
FAILING = [{"__typename": "CheckRun", "status": "COMPLETED", "conclusion": "FAILURE"}]
PENDING = [{"__typename": "CheckRun", "status": "IN_PROGRESS", "conclusion": ""}]


def _load(name: str, filename: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


jev = _load("factory_jev_shadow_selective", "factory_jev_shadow.py")
disposition = _load("factory_loop_disposition_selective", "factory_loop_disposition.py")


def issue(number: int, labels: list[str] | None = None) -> dict[str, Any]:
    return {
        "number": number,
        "title": f"Product issue {number}",
        "body": "Improve reader reliability.",
        "state": "OPEN",
        "createdAt": f"2026-10-{1 + number % 28:02d}T12:00:00Z",
        "labels": [
            {"name": label}
            for label in (labels or ["factory:unowned", "ralph-priority:medium"])
        ],
    }


def pr(
    number: int,
    stage: str,
    *,
    labels: list[str] | None = None,
    checks: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    names = ["factory", "factory:unowned", stage, *(labels or [])]
    return {
        "number": number,
        "title": "Completion work",
        "body": "",
        "state": "OPEN",
        "isDraft": False,
        "headRefName": f"factory/6-{90000 + number}-{number}-completion",
        "headRefOid": HEAD,
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "createdAt": "2026-10-30T12:00:00Z",
        "statusCheckRollup": checks or [],
        "labels": [{"name": name} for name in names],
    }


def forbidden(_payload: dict[str, Any], _key: str) -> dict[str, Any]:
    raise AssertionError("routine or unauthorized path called the paid provider")


def test_routine_selection_reports_deterministic_order_with_zero_jev_calls() -> None:
    rows = [issue(50001), issue(50002), issue(50003)]
    prs = [pr(50101, "factory:review"), pr(50102, "factory:ci", checks=FAILING)]
    report = jev.select_report(rows, prs, "configured-key", client=forbidden)
    assert report["mode"] == "deterministic"
    assert report["status"] == "unchanged"
    assert report["surface"] == "issue-selection"
    assert report["reason"] == "deterministic policy primary; Jev not called"
    assert report["baseline"] == [
        candidate.number for candidate in jev.comparable_issues(rows, prs)
    ]
    completion = jev.select_report([], prs, "configured-key", client=forbidden)
    assert completion["mode"] == "deterministic"
    assert completion["surface"] == "pr-completion"
    assert completion["chosen"] is None
    assert completion["baseline"] == [
        action.action_id
        for action in jev.select_action_window(jev.completion_actions([], prs))
    ]


def test_routine_cli_with_configured_key_makes_no_provider_call(
    tmp_path: Path,
) -> None:
    issue_file = tmp_path / "issues.json"
    pr_file = tmp_path / "prs.json"
    issue_file.write_text(json.dumps([issue(50100), issue(50101)]), encoding="utf-8")
    pr_file.write_text(json.dumps([]), encoding="utf-8")
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("FACTORY_JEV_SELECTIVE")
    }
    env["OPENROUTER_JEV_API_KEY"] = "configured-key"
    completed = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS / "factory_jev_shadow.py"),
            "--issues",
            str(issue_file),
            "--prs",
            str(pr_file),
        ],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    assert completed.returncode == 0, completed.stderr
    assert "deterministic policy primary; Jev not called" in completed.stdout
    assert "provider" not in completed.stdout


def test_missing_key_or_provider_failure_keeps_deterministic_behavior() -> None:
    rows = [issue(50200), issue(50201), issue(50202)]
    baseline = [candidate.number for candidate in jev.comparable_issues(rows, [])]
    missing = jev.select_report(
        rows, [], "", client=forbidden, selective=True, budget_cents=100
    )
    assert missing["status"] == "unchanged"
    assert missing["shadow"] == baseline
    assert "missing dedicated key" in missing["reason"]

    def offline(_payload: dict[str, Any], _key: str) -> dict[str, Any]:
        raise OSError("provider offline")

    failed = jev.select_report(
        rows, [], "key", client=offline, selective=True, budget_cents=100
    )
    assert failed["status"] == "unchanged"
    assert failed["shadow"] == baseline

    prs = [pr(50210, "factory:review")]
    failed_completion = jev.select_report(
        [], prs, "key", client=offline, selective=True, budget_cents=100
    )
    assert failed_completion["chosen"] is None
    assert failed_completion["baseline"] == ["pr-50210"]


def test_workflow_removes_routine_jev_ranking_and_worker_order_calls() -> None:
    workflow = WORKFLOW.read_text(encoding="utf-8")
    assert "Rank factory work selection with Jev" not in workflow
    assert "FACTORY_JEV_RANKING_FILE" not in workflow
    assert "factory_jev_shadow.py" not in workflow
    assert "Jev may promote one already-eligible worker" not in workflow
    assert "--workers" not in workflow
    # Selective recovery surfaces stay available behind the budget gate.
    assert "Review aged PRs with Jev without discarding code" in workflow
    assert "Clear self-healable factory stalls" in workflow


def evidence(number: int) -> Any:
    return disposition.Evidence(
        pr=number,
        title="Normalize the API key",
        stage="factory:review",
        loop_text="4 of 5 worker runs changed nothing.",
        reason="work_failure",
        runs=5,
        wasted=4,
        issue_state="open",
        real_files=2,
        real_lines=10,
        retries=0,
        splittable=False,
        conflicted=False,
    )


def recovery_reply(payload: dict[str, Any]) -> dict[str, Any]:
    answers: dict[str, Any] = {}
    for question in payload["questions"]:
        answers[question] = {
            "type": "choice",
            "choice": disposition.REPAIR,
            "probabilities": {
                disposition.REPAIR: 0.8,
                disposition.REQUEUE: 0.2,
            },
            "confidence": 0.8,
        }
    return {
        "model": disposition.MODEL,
        "usage": {"cost": 0.0001},
        "answers": answers,
    }


def test_ambiguous_recovery_jev_path_is_one_bounded_call_and_falls_back() -> None:
    calls: list[dict[str, Any]] = []

    def client(payload: dict[str, Any], _key: str) -> dict[str, Any]:
        calls.append(payload)
        return recovery_reply(payload)

    items = {60000 + index: evidence(60000 + index) for index in range(10)}
    chosen = disposition.ask(items, "key", client=client, budget_cents=100)
    assert len(calls) == 1
    assert len(calls[0]["questions"]) == disposition.BATCH
    assert len(chosen) == disposition.BATCH
    assert all(value.source == "jev" for value in chosen.values())

    def uncertain(payload: dict[str, Any], _key: str) -> dict[str, Any]:
        reply = recovery_reply(payload)
        reply.pop("usage")
        return reply

    fallback = disposition.choose(
        {60001: evidence(60001)}, api_key="key", client=uncertain, budget_cents=100
    )
    assert fallback[60001].source == "evidence"
    assert fallback[60001].choice == disposition.REPAIR

    def over_budget(payload: dict[str, Any], _key: str) -> dict[str, Any]:
        reply = recovery_reply(payload)
        reply["usage"] = {"cost": 5.0}
        return reply

    capped = disposition.choose(
        {60001: evidence(60001)}, api_key="key", client=over_budget, budget_cents=100
    )
    assert capped[60001].source == "evidence"

    no_budget = disposition.choose(
        {60001: evidence(60001)}, api_key="key", client=forbidden, budget_cents=0
    )
    assert no_budget[60001].source == "evidence"
    no_key = disposition.choose({60001: evidence(60001)}, api_key="", client=forbidden)
    assert no_key[60001].source == "evidence"


def test_completion_choice_with_cost_uncertainty_falls_back_to_deterministic() -> None:
    prs = [
        pr(60101, "factory:review"),
        pr(60102, "factory:ci", checks=FAILING),
    ]
    ids = [action.action_id for action in jev.completion_actions([], prs)]
    base = {
        "model": jev.MODEL,
        "id": "gen-dec-uncertain",
        "answers": {
            "next_action": {
                "type": "choice",
                "choice": ids[1],
                "probabilities": {ids[0]: 0.1, ids[1]: 0.9},
                "confidence": 0.9,
            }
        },
    }
    missing_cost = jev.completion_report(
        [], prs, "key", client=lambda _p, _k: base, budget_cents=100
    )
    assert missing_cost["status"] == "unchanged"
    assert missing_cost["chosen"] is None
    assert "cost uncertainty" in missing_cost["reason"]

    expensive = {
        **base,
        "usage": {"cost": 5.0, "input_tokens": 10, "output_tokens": 1},
    }
    over_budget = jev.completion_report(
        [], prs, "key", client=lambda _p, _k: expensive, budget_cents=100
    )
    assert over_budget["status"] == "unchanged"
    assert over_budget["chosen"] is None
    assert "cost uncertainty" in over_budget["reason"]


def test_withheld_jev_preserves_priority_and_work_gates() -> None:
    rows = [
        issue(60200, ["factory:unowned", "main-breakage", "priority:P0"]),
        issue(60201, ["factory:unowned", "bug", "user-reported"]),
        issue(60202, ["factory:42", "ralph-priority:medium"]),
        issue(60203),
        issue(60204),
    ]
    prs = [
        pr(60250, "factory:ci", checks=PENDING),
        pr(60251, "factory:ci", checks=FAILING),
        pr(60252, "factory:review"),
    ]
    report = jev.select_report(
        rows, prs, "key", client=forbidden, selective=True, budget_cents=0
    )
    assert report["mode"] == "deterministic"
    assert report["baseline"] == [60203, 60204]
    assert not {60200, 60201, 60202} & set(report["baseline"])
    assert report["backpressure"]["pr_wip_limit"] == jev.FACTORY_PR_WIP_LIMIT
    assert (
        report["backpressure"]["review_backlog_limit"]
        == jev.FACTORY_REVIEW_BACKLOG_LIMIT
    )
    completion = jev.deterministic_report([], prs)
    assert completion["baseline"] == ["pr-60251", "pr-60252"]
    assert "pr-60250" not in completion["baseline"]
    assert "wip_saturated" in completion
    assert "review_backlog_saturated" in completion


def test_selective_worker_order_requires_authorized_budget_and_known_cost() -> None:
    workers = ["91", "92"]
    ordered, report = jev.choose_worker_order(
        workers, {"workers": []}, "key", client=forbidden, budget_cents=0
    )
    assert ordered == workers
    assert report["reason"] == "selective Jev budget not authorized"

    def no_usage(_payload: dict[str, Any], _key: str) -> dict[str, Any]:
        return {
            "model": jev.MODEL,
            "answers": {
                "next_action": {
                    "type": "choice",
                    "choice": "92",
                    "confidence": 0.9,
                    "probabilities": {"91": 0.1, "92": 0.9},
                }
            },
        }

    ordered, report = jev.choose_worker_order(
        workers, {"workers": []}, "key", client=no_usage, budget_cents=100
    )
    assert ordered == workers
    assert "cost uncertainty" in report["reason"]
