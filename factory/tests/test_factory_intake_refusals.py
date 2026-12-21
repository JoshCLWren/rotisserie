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
