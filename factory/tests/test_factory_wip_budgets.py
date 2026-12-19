"""Capability-aware per-action WIP budgets (see factory_work_policy_wip)."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / ".github" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
SPEC = importlib.util.spec_from_file_location(
    "factory_work_policy_wip_budgets_under_test", SCRIPTS / "factory_work_policy.py"
)
assert SPEC is not None and SPEC.loader is not None
policy = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = policy
SPEC.loader.exec_module(policy)


def issue_fixture(number: int) -> dict[str, object]:
    """An unowned issue that would otherwise be executable."""
    return {
        "number": number,
        "state": "OPEN",
        "title": f"Issue {number}",
        "labels": [{"name": "factory:unowned"}],
        "createdAt": "2026-08-16T00:00:00Z",
    }


def pr_fixture(
    *,
    number: int,
    issue: int,
    labels: list[str],
    mergeable: str = "MERGEABLE",
    merge_state: str = "CLEAN",
) -> dict[str, object]:
    """A factory-managed PR fixture linked to one issue."""
    return {
        "number": number,
        "state": "OPEN",
        "isDraft": False,
        "labels": [{"name": label} for label in labels],
        "headRefName": f"factory/18-{issue}-nvidia",
        "headRefOid": "a" * 40,
        "body": "Worker: opencode-free-model-factory-18",
        "createdAt": "2026-08-16T01:00:00Z",
        "mergeable": mergeable,
        "mergeStateStatus": merge_state,
    }


def owned(labels: list[str], item: dict[str, object]) -> dict[str, object]:
    """Fixture with an explicit owner label set."""
    return dict(item, labels=[{"name": name} for name in labels])


def repair_prs(count: int, *, start: int = 30, owner_start: int = 6) -> list[dict[str, object]]:
    """Owned repair PRs that consume the repair budget without being candidates."""
    return [
        pr_fixture(
            number=start + index, issue=start + 200 + index,
            labels=["factory", f"factory:{owner_start + index}", "factory:ci"],
        )
        for index in range(count)
    ]


def owned(labels: list[str], item: dict[str, object]) -> dict[str, object]:
    """Fixture with an explicit owner label set."""
    return dict(item, labels=[{"name": name} for name in labels])


def repair_prs(count: int, *, start: int = 30, owner_start: int = 6) -> list[dict[str, object]]:
    """Owned repair PRs that consume the repair budget without being candidates."""
    return [
        pr_fixture(
            number=start + index, issue=start + 200 + index,
            labels=["factory", f"factory:{owner_start + index}", "factory:ci"],
        )
        for index in range(count)
    ]


def test_action_wip_counts_only_active_leases_per_action() -> None:
    """Each action class counts its own active leases, not every open item."""
    import importlib

    backlog = importlib.import_module("factory_work_policy_backlog")
    issues = [
        owned(["factory:5", "factory:building"], issue_fixture(1)),
        issue_fixture(2),
    ]
    prs = [
        pr_fixture(number=10, issue=100, labels=["factory", "factory:5", "factory:review"]),
        pr_fixture(number=11, issue=101, labels=["factory", "factory:6", "factory:ci"]),
        pr_fixture(number=12, issue=102, labels=["factory", "factory:7", "factory:changes-requested"]),
        pr_fixture(number=13, issue=103, labels=["factory", "factory:8", "factory:review", "factory:ready"]),
        pr_fixture(number=14, issue=104, labels=["factory", "factory:unowned", "factory:review"]),
        pr_fixture(
            number=15, issue=105, labels=["factory", "factory:9", "factory:review"],
            mergeable="CONFLICTING", merge_state="DIRTY",
        ),
    ]
    assert backlog.action_wip_counts(issues, prs) == {
        "implement": 1, "review": 1, "findings": 1, "repair": 2,
    }


def test_repair_saturation_does_not_stop_implementation_intake() -> None:
    """A repair lane the fleet rarely completes must not hold back new work."""
    selected = policy.build_candidates(
        [issue_fixture(300)], repair_prs(2), wip_limits={'repair': 2, 'implement': 6, 'review': 8},
    )
    assert ("issue", 300) in {(item.kind, item.number) for item in selected}


def test_repair_budget_bounds_new_repair_leases() -> None:
    """At the repair budget, another repair candidate is not offered."""
    prs = [
        *repair_prs(2),
        pr_fixture(number=40, issue=240, labels=["factory", "factory:unowned", "factory:ci"]),
    ]
    assert 40 not in {item.number for item in policy.build_candidates([], prs, wip_limits={'repair': 2})}


def test_override_bypasses_a_saturated_action_budget() -> None:
    """An operator override still offers a repair beyond its budget."""
    prs = [
        *repair_prs(2),
        pr_fixture(number=41, issue=241, labels=["factory", "factory:unowned", "factory:ci", "factory:override"]),
    ]
    assert 41 in {item.number for item in policy.build_candidates([], prs, wip_limits={'repair': 2})}


def test_review_budget_bounds_new_review_leases() -> None:
    """Review leases are bounded by their own budget as well."""
    owned_reviews = [
        pr_fixture(number=50 + index, issue=250 + index, labels=["factory", f"factory:{6 + index}", "factory:review"])
        for index in range(2)
    ]
    candidate = pr_fixture(number=60, issue=260, labels=["factory", "factory:unowned", "factory:review"])
    assert 60 not in {item.number for item in policy.build_candidates([], [*owned_reviews, candidate], wip_limits={'review': 2})}


def test_total_wip_ceiling_still_gates_intake() -> None:
    """The total lease ceiling remains a hard cap above the per-action budgets."""
    prs = [
        pr_fixture(number=70 + index, issue=270 + index, labels=["factory", f"factory:{6 + index}", "factory:review"])
        for index in range(8)
    ]
    selected = policy.build_candidates(
        [issue_fixture(400)], prs, pr_wip_limit=8, wip_limits={'review': 8, 'implement': 6},
    )
    assert all(item.kind == "pr" for item in selected)


def test_implementation_budget_gates_new_issues() -> None:
    """A full implementation lane is a real reason to stop opening work."""
    issues = [
        owned(["factory", f"factory:{6 + index}", "factory:building"], issue_fixture(500 + index))
        for index in range(2)
    ]
    selected = policy.build_candidates(
        [*issues, issue_fixture(600)], [], wip_limits={'implement': 2, 'review': 8},
    )
    assert 600 not in {item.number for item in selected}


def waiting_repairs(count: int, *, start: int = 90) -> list[dict[str, object]]:
    """Unowned red PRs waiting for a repair lease."""
    return [
        pr_fixture(
            number=start + index, issue=start + 200 + index,
            labels=["factory", "factory:unowned", "factory:ci"],
        )
        for index in range(count)
    ]


def test_repair_limit_is_zero_when_the_red_queue_is_empty() -> None:
    """Depth zero derives zero repair slots, not the old static two."""
    import importlib

    wip = importlib.import_module("factory_work_policy_wip")
    assert wip.budgets([], [])["repair"]["limit"] == 0
    assert wip.budgets([], waiting_repairs(1))["repair"]["limit"] == 1


def test_repair_limit_derives_from_depth_and_idle_up_to_the_ceiling() -> None:
    """Ten waiting repairs with idle capacity derive up to the ceiling."""
    import importlib

    wip = importlib.import_module("factory_work_policy_wip")
    prs = waiting_repairs(10)
    assert wip.budgets([], prs, pr_wip_limit=12)["repair"]["limit"] == 8
    # Idle PR-WIP slots bound the derivation: other leases and external
    # claims holding the remaining slots leave no room for new repairs.
    assert wip.budgets([], prs, pr_wip_limit=3)["repair"]["limit"] == 3
    assert wip.budgets([], prs, pr_wip_limit=12, external_wip=9)["repair"]["limit"] == 3


def test_repair_operator_ceiling_lower_than_derived_wins() -> None:
    """An operator ceiling of two stays two however deep the red queue is."""
    import importlib

    wip = importlib.import_module("factory_work_policy_wip")
    prs = waiting_repairs(10)
    assert wip.budgets([], prs, {"repair": 2}, pr_wip_limit=12)["repair"]["limit"] == 2
    # The review cap is the hard ceiling even when the operator raises repair.
    assert wip.budgets([], prs, {"repair": 20, "review": 6}, pr_wip_limit=12)["repair"]["limit"] == 6


def test_main_breakage_repair_jumps_the_queue_within_derived_slots() -> None:
    """Existing priority order puts main-breakage repairs first once a slot derives."""
    active = repair_prs(2)  # the old static cap would have blocked every repair below
    normal = pr_fixture(number=41, issue=241, labels=["factory", "factory:unowned", "factory:ci"])
    urgent = dict(
        pr_fixture(
            number=42, issue=242,
            labels=["factory", "factory:unowned", "factory:ci", "main-breakage"],
        ),
        createdAt="2026-08-17T01:00:00Z",
    )
    selected = policy.build_candidates([], [*active, normal, urgent])
    numbers = [item.number for item in selected]
    assert numbers[0] == 42
    assert 41 in numbers


def test_loop_held_repairs_do_not_create_slots() -> None:
    """Loop-breaker-held PRs wait on a person; they must not inflate the derivation."""
    import importlib

    wip = importlib.import_module("factory_work_policy_wip")
    held = [
        dict(pr, factoryLoopHold="held: loop-parked")
        for pr in waiting_repairs(5, start=110)
    ]
    rows = wip.budgets([], [*repair_prs(2), *held], pr_wip_limit=12)
    assert rows["repair"] == {"count": 2, "limit": 2, "full": True}


def test_no_diff_loop_breaker_counts_unaffected_by_derivation() -> None:
    """Deriving slots never resets current-commit no-diff retry counts."""
    attempts = [
        policy.NoDiffAttempt(
            kind="pr", number=40, epoch=1_700_000_000 + index, sha="a" * 40,
            stage="factory:ci", conflicted=False,
            reason="repair-no-persisted-change-handoff",
        )
        for index in range(policy.FACTORY_NO_DIFF_RETRY_LIMIT)
    ]
    match = {"pr_number": 40, "head_sha": "a" * 40, "stage": "factory:ci", "conflicted": False}
    assert policy.matching_pr_no_diff_attempts(attempts, **match) == policy.FACTORY_NO_DIFF_RETRY_LIMIT
    assert policy.matching_pr_no_diff_attempts(attempts[:-1], **match) == (
        policy.FACTORY_NO_DIFF_RETRY_LIMIT - 1
    )


def saturated_higher_lanes() -> tuple[list[dict[str, object]], list[dict[str, object]], list[dict[str, object]]]:
    """Implementation, review and findings demand each at its cap."""
    issues = [issue_fixture(700 + index) for index in range(6)]
    reviews = [
        pr_fixture(
            number=120 + index, issue=320 + index,
            labels=["factory", "factory:unowned", "factory:review"],
        )
        for index in range(8)
    ]
    findings = [
        pr_fixture(
            number=140 + index, issue=340 + index,
            labels=["factory", "factory:unowned", "factory:changes-requested"],
        )
        for index in range(4)
    ]
    return issues, reviews, findings


def test_repair_gets_no_slots_when_higher_lanes_claim_all_idle_capacity() -> None:
    """Review at cap plus deep findings/implementation/red queues starves normal repair."""
    import importlib

    wip = importlib.import_module("factory_work_policy_wip")
    issues, reviews, findings = saturated_higher_lanes()
    repairs = waiting_repairs(10)
    rows = wip.budgets(issues, [*reviews, *findings, *repairs], pr_wip_limit=12)
    assert rows["repair"]["limit"] == 0
    assert rows["review"] == {"count": 0, "limit": 8, "full": False}
    assert rows["implement"] == {"count": 0, "limit": 6, "full": False}
    selected = policy.build_candidates(issues, [*reviews, *findings, *repairs])
    numbers = {item.number for item in selected}
    assert {pr["number"] for pr in repairs}.isdisjoint(numbers)
    assert {pr["number"] for pr in reviews} <= numbers
    assert {pr["number"] for pr in findings} <= numbers
    # Fresh issues wait behind the review-backlog gate in this pass; their
    # guaranteed slots are what starved normal repairs above.


def test_repair_expands_to_depth_when_higher_lanes_are_idle() -> None:
    """The reverse pass: no higher-lane demand leaves idle capacity to repairs."""
    import importlib

    wip = importlib.import_module("factory_work_policy_wip")
    repairs = waiting_repairs(10)
    rows = wip.budgets([], repairs, pr_wip_limit=12)
    assert rows["repair"]["limit"] == 8
    selected = policy.build_candidates([], repairs)
    assert {item.number for item in selected} == {pr["number"] for pr in repairs}


def test_main_breakage_repair_claims_before_the_guaranteed_lanes() -> None:
    """Main-breakage repair is first in derivation order, ahead of the guarantees."""
    import importlib

    wip = importlib.import_module("factory_work_policy_wip")
    issues, reviews, findings = saturated_higher_lanes()
    repairs = waiting_repairs(10)
    urgent = pr_fixture(
        number=150, issue=350,
        labels=["factory", "factory:unowned", "factory:ci", "main-breakage"],
    )
    prs = [*reviews, *findings, urgent, *repairs]
    rows = wip.budgets([*issues], prs, pr_wip_limit=12)
    assert rows["repair"]["limit"] == 1
    selected = policy.build_candidates(issues, prs)
    repair_order = [item.number for item in selected if item.number in {150, *(pr["number"] for pr in repairs)}]
    assert repair_order[0] == 150
