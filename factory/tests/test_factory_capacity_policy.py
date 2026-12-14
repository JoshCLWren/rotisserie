"""Regression coverage for demand-driven factory capacity allocation."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / ".github" / "scripts" / "factory_capacity_policy.py"
sys.path.insert(0, str(SCRIPT.parent))
SPEC = importlib.util.spec_from_file_location("factory_capacity_policy", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
policy = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = policy
SPEC.loader.exec_module(policy)


def _enable_omniroute(monkeypatch) -> None:
    """Re-enable OmniRoute for capacity-math assertions during the incident freeze."""
    monkeypatch.setenv("FACTORY_OMNIROUTE_ENABLED", "on")


def demand(completion: int, production: int, idle: int):
    return policy.FleetDemand(
        completion=completion,
        production=production,
        idle_workers=idle,
    )


def test_completion_uses_full_idle_fleet_when_no_production_waits():
    current = demand(completion=35, production=0, idle=30)
    assert policy.completion_worker_target(current) == 30
    assert policy.production_worker_target(current) == 0


def test_mixed_workload_allocates_capacity_by_current_demand_ratio():
    current = demand(completion=30, production=10, idle=20)
    assert current.completion_share == 0.75
    assert policy.completion_worker_target(current) == 18
    assert policy.production_worker_target(current) == 2


def test_small_completion_queue_does_not_capture_the_whole_fleet():
    current = demand(completion=2, production=18, idle=10)
    assert policy.completion_worker_target(current) == 1
    assert policy.production_worker_target(current) == 9


def test_completion_demand_never_starves_when_idle_capacity_exists():
    current = demand(completion=1, production=999, idle=8)
    assert policy.completion_worker_target(current) == 1


def test_targets_are_bounded_by_real_queue_depth_and_capacity():
    assert policy.completion_worker_target(demand(3, 0, 50)) == 3
    assert policy.completion_worker_target(demand(50, 0, 3)) == 3
    assert policy.completion_worker_target(demand(0, 50, 10)) == 0


def test_enabled_omniroute_free_entry_cap_default_is_three_concurrent_units(monkeypatch):
    _enable_omniroute(monkeypatch)
    assert policy.DEFAULT_OMNIROUTE_FREE_ENTRY_CAP == 3
    assert policy.remaining_entry_slots(0) == 3
    assert policy.remaining_entry_slots(2) == 1
    assert policy.remaining_entry_slots(3) == 0
    assert policy.remaining_entry_slots(12) == 0


def test_enabled_omniroute_free_entry_cap_bounds_idle_workers_without_erasing_demand(monkeypatch):
    _enable_omniroute(monkeypatch)
    current = demand(completion=35, production=10, idle=30)
    capped = policy.apply_entry_cap(current, in_flight=1)

    assert capped.completion == 35
    assert capped.production == 10
    assert capped.idle_workers == 2
    assert policy.completion_worker_target(capped) == 2
    assert policy.production_worker_target(capped) == 0


def test_enabled_omniroute_cap_leaves_idle_unchanged_inside_budget(monkeypatch):
    _enable_omniroute(monkeypatch)
    current = demand(completion=2, production=1, idle=2)
    assert policy.apply_entry_cap(current, in_flight=0) is current


def test_exhausted_enabled_omniroute_free_entry_cap_allocates_no_workers(monkeypatch):
    _enable_omniroute(monkeypatch)
    current = policy.apply_entry_cap(demand(20, 20, 20), in_flight=3)
    assert current.idle_workers == 0
    assert policy.completion_worker_target(current) == 0
    assert policy.production_worker_target(current) == 0


def test_entry_slot_counts_reject_negative_inputs(monkeypatch):
    _enable_omniroute(monkeypatch)
    try:
        policy.remaining_entry_slots(-1)
    except ValueError as exc:
        assert "in-flight" in str(exc)
    else:
        raise AssertionError("negative in-flight must fail closed")
    try:
        policy.remaining_entry_slots(0, cap=-1)
    except ValueError as exc:
        assert "cap" in str(exc)
    else:
        raise AssertionError("negative cap must fail closed")


def test_omniroute_disabled_uses_operator_entry_cap(monkeypatch):
    monkeypatch.delenv("FACTORY_OMNIROUTE_ENABLED", raising=False)
    monkeypatch.delenv("FACTORY_ENTRY_CAP", raising=False)
    assert policy.omniroute_enabled() is False
    assert policy.entry_cap() == policy.DEFAULT_ENTRY_CAP == 12
    assert policy.remaining_entry_slots(0) == policy.DEFAULT_ENTRY_CAP
    assert policy.remaining_entry_slots(3) == policy.DEFAULT_ENTRY_CAP - 3
    capped = policy.apply_entry_cap(demand(20, 20, 20), in_flight=0)
    assert capped.idle_workers == policy.DEFAULT_ENTRY_CAP


def test_operator_entry_cap_changes_flag_off_capacity(monkeypatch):
    """The flag-off cap is an operator setting, not a hardcoded vendor budget."""
    monkeypatch.delenv("FACTORY_OMNIROUTE_ENABLED", raising=False)
    monkeypatch.setenv("FACTORY_ENTRY_CAP", "7")
    assert policy.entry_cap() == 7
    assert policy.remaining_entry_slots(2) == 5
    capped = policy.apply_entry_cap(demand(20, 20, 20), in_flight=0)
    assert capped.idle_workers == 7


def test_operator_entry_cap_reads_the_delivered_repository_variable(monkeypatch):
    monkeypatch.delenv("FACTORY_OMNIROUTE_ENABLED", raising=False)
    monkeypatch.delenv("FACTORY_ENTRY_CAP", raising=False)
    monkeypatch.setenv("FACTORY_REPO_VARS", '{"FACTORY_ENTRY_CAP": "9"}')
    assert policy.entry_cap() == 9


def test_omniroute_reenable_restores_free_entry_capacity(monkeypatch):
    monkeypatch.setenv("FACTORY_OMNIROUTE_ENABLED", "on")
    monkeypatch.setenv("FACTORY_ENTRY_CAP", "7")
    assert policy.omniroute_enabled() is True
    assert policy.remaining_entry_slots(0) == policy.DEFAULT_OMNIROUTE_FREE_ENTRY_CAP


def test_backlogged_completion_beats_unbounded_fresh_issue_intake():
    """Eight review PRs need eight finishers, not one reviewer versus 100 new issues."""
    current = demand(completion=8, production=100, idle=12)
    assert policy.completion_worker_target(current) == 8
    assert policy.production_worker_target(current) == 4


def test_three_pending_prs_trigger_completion_priority_without_starving_capacity():
    current = demand(completion=3, production=1000, idle=20)
    assert policy.completion_worker_target(current) == 3
    assert policy.production_worker_target(current) == 17


def test_repair_target_zero_depth_or_zero_idle_gives_zero_slots():
    target = policy.repair_worker_target
    assert target(waiting_repair=0, idle_slots=12, ceiling=8, hard_ceiling=8) == 0
    assert target(waiting_repair=10, idle_slots=0, ceiling=8, hard_ceiling=8) == 0


def test_repair_target_depth_ten_uses_idle_capacity_up_to_ceiling():
    target = policy.repair_worker_target
    assert target(waiting_repair=10, idle_slots=12, ceiling=8, hard_ceiling=8) == 8
    assert target(waiting_repair=10, idle_slots=3, ceiling=8, hard_ceiling=8) == 3
    assert target(waiting_repair=2, idle_slots=12, ceiling=8, hard_ceiling=8) == 2


def test_repair_target_operator_ceiling_wins_over_derived_slots():
    target = policy.repair_worker_target
    assert target(waiting_repair=10, idle_slots=12, ceiling=2, hard_ceiling=8) == 2


def test_repair_target_hard_ceiling_bounds_even_a_raised_operator_ceiling():
    target = policy.repair_worker_target
    assert target(waiting_repair=10, idle_slots=12, ceiling=20, hard_ceiling=8) == 8
    assert target(waiting_repair=10, idle_slots=12, ceiling=20, hard_ceiling=4) == 4


def test_repair_target_rejects_negative_inputs():
    target = policy.repair_worker_target
    for field in ("waiting_repair", "idle_slots", "ceiling", "hard_ceiling", "guaranteed_slots"):
        kwargs = {
            "waiting_repair": 1, "idle_slots": 1, "ceiling": 1, "hard_ceiling": 1,
            "guaranteed_slots": 0,
        }
        kwargs[field] = -1
        try:
            target(**kwargs)
        except ValueError as exc:
            assert field in str(exc)
        else:
            raise AssertionError(f"negative {field} must fail closed")


def test_guaranteed_lane_slots_sum_waiting_demand_up_to_each_cap():
    guaranteed = policy.guaranteed_lane_slots(
        waiting_review=20, review_cap=8,
        waiting_findings=10, findings_cap=4,
        waiting_implement=100, implement_cap=6,
    )
    assert guaranteed == 8 + 4 + 6
    assert policy.guaranteed_lane_slots(
        waiting_review=0, review_cap=8,
        waiting_findings=0, findings_cap=4,
        waiting_implement=0, implement_cap=6,
    ) == 0


def test_repair_target_receives_only_capacity_after_guarantees():
    target = policy.repair_worker_target
    assert target(
        waiting_repair=10, idle_slots=12, ceiling=8, hard_ceiling=8,
        guaranteed_slots=5,
    ) == 7
    assert target(
        waiting_repair=10, idle_slots=12, ceiling=8, hard_ceiling=8,
        guaranteed_slots=18,
    ) == 0
