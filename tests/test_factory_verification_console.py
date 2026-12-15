"""Baste reads an evidence-only run as verified, never as missing or unreadable."""

from __future__ import annotations

import json
from datetime import UTC, datetime

from rotisserie.factory_console.service.outcomes import judge, routine_assignments
from rotisserie.factory_console.tracker import Result, WorkerOutcome
from rotisserie.factory_console.verdicts import outcome_class, parse_outcome

START = datetime(2026, 11, 22, 4, 0, tzinfo=UTC)
HEAD = "a" * 40


def lines(verdict: str, outcome: str) -> str:
    recorded = {
        "class": outcome,
        "infra": False,
        "head": HEAD,
        "source": "",
        "model": "",
        "target": "issue:5955",
        "kind": "verify",
        "selection": "",
    }
    return (
        f"2026-11-22T04:09:01Z [factory-outcome] {verdict}: Evidence-only verification "
        "verified for issue #5955: all criteria verified\n"
        f"2026-11-22T04:09:01Z [factory-outcome-class] {json.dumps(recorded)}\n"
    )


def test_verified_run_parses_as_verified_without_a_pr() -> None:
    parsed = parse_outcome(lines("evidence_verified", "success"))
    assert parsed is not None
    assert parsed.result is Result.VERIFIED
    assert parsed.pr is None
    recorded = outcome_class(lines("evidence_verified", "success"))
    assert recorded["class"] == "success"
    assert recorded["kind"] == "verify"
    assert recorded["target"] == "issue:5955"
    assert recorded["model"] == ""


def test_held_runs_parse_as_failed_with_their_store_class() -> None:
    for verdict, outcome in (("failed", "work_failure"), ("failed", "environment_failure")):
        parsed = parse_outcome(lines(verdict, outcome))
        assert parsed is not None and parsed.result is Result.FAILED
        assert outcome_class(lines(verdict, outcome))["class"] == outcome


def test_verify_goal_is_met_without_a_pull_request() -> None:
    verified = WorkerOutcome(Result.VERIFIED, "Evidence-only verification verified")
    assert judge("verify", "issue", {}, verified)[0] == "met"
    # A decisive defect finding completed the verification and routed to implementation.
    routed = WorkerOutcome(Result.COMPLETED, "Evidence-only verification implementation-required")
    assert judge("verify", "issue", {}, routed)[0] == "met"
    failed = WorkerOutcome(Result.FAILED, "Evidence-only verification unverified")
    goal, text = judge("verify", "issue", {}, failed)
    assert goal == "not-met"
    assert "did not complete" in text
    assert judge("verify", "issue", {}, None)[0] == "pending"


def test_routine_assignment_keeps_the_verify_action() -> None:
    log = (
        '2026-11-22T04:09:01Z Factory 17 assignment: {"kind": "issue", "number": 5955, '
        '"worker": "17", "stage": "factory:building", "action": "verify"}\n'
        '2026-11-22T04:09:02Z Factory 18 assignment: {"kind": "issue", "number": 3483, '
        '"worker": "18", "stage": "factory:building"}\n'
    )
    found = routine_assignments(log, START)
    assert [(item.number, item.action) for item in found] == [(5955, "verify"), (3483, "implement")]
