"""The candidate builder says which gate dropped an item, with that gate's numbers."""

from __future__ import annotations

import importlib
from typing import Any

policy = importlib.import_module("factory_work_policy")


def _issue(number: int, *labels: str, body: str = "") -> dict[str, Any]:
    return {"number": number, "title": "t", "body": body, "labels": ["factory:unowned", *labels]}


def _refused(issues: list[dict[str, Any]], prs: list[dict[str, Any]] = [], **limits: Any):
    found: dict[str, Any] = {}
    kept = policy.build_candidates(issues, prs, refused=found, **limits)
    return {c.number for c in kept}, {k: [r.gate for r in v] for k, v in found.items()}, found


def test_full_open_work_limit_is_named_with_its_numbers() -> None:
    kept, gates, found = _refused([_issue(1)], external_wip=35, pr_wip_limit=8)
    assert kept == set()
    assert gates == {"issue:1": ["wip-limit"]}
    assert (found["issue:1"][0].count, found["issue:1"][0].limit) == (35, 8)


def test_incident_split_and_partial_pr_holds_are_named() -> None:
    partial = {
        "number": 90,
        "title": "slice",
        "body": "Part of #3.",
        "headRefName": "x",
        "labels": [],
    }
    issues = [_issue(1), _issue(2, "umbrella"), _issue(3), _issue(4, "factory:incident")]
    _, gates, found = _refused(issues, [partial], incidents={4: 1})
    assert gates["issue:1"] == ["incident"]
    assert "needs-split" in gates["issue:2"]
    assert "partial-pr" in gates["issue:3"]
    assert next(r for r in found["issue:3"] if r.gate == "partial-pr").prs == (90,)


def test_explain_counts_outside_claims_like_the_ranking_does() -> None:
    report = policy.explain_issue_report(
        1,
        _issue(1),
        issues=[_issue(1)],
        prs=[],
        no_diff_attempts={},
        intake=None,
        open_blocker=None,
        pr_wip_limit=8,
        external_wip=35,
    )
    assert [r["gate"] for r in report["refused"]] == ["wip-limit"]
    assert report["dynamic_gates"]["external_wip"] == 35


def _pr(number: int, **fields: Any) -> dict[str, Any]:
    return {
        "number": number,
        "title": f"Fix #{number + 100}",
        "body": "",
        "labels": ["factory", "factory:unowned", "factory:changes-requested"],
        "headRefName": f"factory/12-{number + 100}-change",
        "headRefOid": "a" * 40,
        **fields,
    }


def _conflicted(number: int = 5) -> dict[str, Any]:
    return _pr(number, mergeable="CONFLICTING", mergeStateStatus="DIRTY")


def _pr_gates(issues: list[dict[str, Any]], prs: list[dict[str, Any]], **limits: Any) -> Any:
    _, _, found = _refused(issues, prs, **limits)
    return [(r.gate, r.count, r.limit) for r in found["pr:5"]]


def test_a_repair_held_by_the_open_work_limit_names_that_limit() -> None:
    assert _pr_gates([], [_conflicted()], external_wip=8, pr_wip_limit=8) == [("wip-limit", 8, 8)]


def test_a_repair_behind_higher_priority_work_says_the_slots_are_reserved() -> None:
    issues = [_issue(1), _issue(2)]
    gates = _pr_gates(issues, [_conflicted()], external_wip=6, pr_wip_limit=8)
    assert gates == [("repair-reserved", 2, 2)]


def test_a_repair_held_by_the_review_ceiling_names_the_review_limit() -> None:
    busy = _pr(6, labels=["factory", "factory:12", "factory:changes-requested"],
               mergeable="CONFLICTING", mergeStateStatus="DIRTY")
    gates = _pr_gates([], [_conflicted(), busy], wip_limits={"review": 1})
    assert gates == [("review-ceiling", 1, 1)]


def test_a_full_repair_limit_is_still_named_as_the_repair_limit() -> None:
    busy = _pr(6, labels=["factory", "factory:12", "factory:changes-requested"],
               mergeable="CONFLICTING", mergeStateStatus="DIRTY")
    gates = _pr_gates([], [_conflicted(), busy], wip_limits={"repair": 1})
    assert gates == [("repair-budget", 1, 1)]


def test_every_urgent_issue_past_the_reserve_slot_is_recorded() -> None:
    backlog = [_pr(n, labels=["factory", "factory:unowned", "factory:review"]) for n in (5, 6)]
    issues = [_issue(n, "priority:P0") for n in (1, 2, 3)]
    kept, gates, found = _refused(issues, backlog, review_backlog_limit=2)
    assert kept & {1, 2, 3} == {1}
    assert gates["issue:2"] == gates["issue:3"] == ["review-limit"]
    assert (found["issue:2"][0].count, found["issue:2"][0].limit) == (2, 2)
    assert found["issue:2"][0].prs == () and found["issue:2"][0].detail == "1"
