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
