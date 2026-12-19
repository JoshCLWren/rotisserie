"""`rotisserie factory stats` counts and ranks each model's track record."""

from __future__ import annotations

from rotisserie.factory_console.commands.report import _by_action, _split_failures
from rotisserie.factory_console.github import Obj
from rotisserie.factory_console.service.efficiency import (
    ACTION_MIN_ATTEMPTS,
    IMPLEMENTER,
    REVIEWER,
    WORKHORSE,
    ActionMetrics,
    ModelMetrics,
    rank_models,
    rate_text,
)


def _model(
    model: str,
    *,
    runs: int = 0,
    delivered: int = 0,
    completed: int = 0,
    failed: int = 0,
    throttle: int = 0,
    other: int = 0,
    implement: tuple[int, int] | None = None,
    review: tuple[int, int] | None = None,
    health: str = "unknown",
) -> ModelMetrics:
    actions = []
    if implement is not None:
        actions.append(ActionMetrics("implement", *implement))
    if review is not None:
        actions.append(ActionMetrics("review", *review))
    return ModelMetrics(
        source="opencode-free",
        model=model,
        runs=runs,
        delivered=delivered,
        completed=completed,
        failed=failed,
        throttle_failures=throttle,
        other_failures=other,
        by_action=tuple(actions),
        health=health,
    )


def test_by_action_counts_prs_for_implement_and_completions_otherwise() -> None:
    kinds: Obj = {
        "review": {"runs": 5, "completed": 3, "delivered": 0},
        "implement": {"runs": 4, "completed": 3, "delivered": 1},
    }
    assert _by_action(kinds) == [("implement", 1, 4), ("review", 3, 5)]


def test_by_action_is_empty_without_kind_counts() -> None:
    assert _by_action({}) == []


def test_rate_text_always_carries_its_sample() -> None:
    assert rate_text(12, 34) == "12/34 (35%)"
    assert rate_text(0, 0) == "0/0"


def test_finish_counts_follow_the_snapshot_producer_semantics() -> None:
    # The producer adds completed, idle and failed runs to `runs` and only the
    # last two non-completed ones to `failed`, so runs - failed is completed + idle.
    record = _model("m", runs=10, completed=5, failed=4)
    assert (record.finished, record.finish_rate) == (6, 0.6)


def test_implement_headline_needs_the_minimum_sample() -> None:
    lucky = _model("lucky", runs=9, delivered=9, implement=(9, 9))
    steady = _model("steady", runs=30, delivered=12, implement=(12, 20))
    ranking = rank_models([lucky, steady], historical=True)
    best = ranking.rank(IMPLEMENTER)
    assert ACTION_MIN_ATTEMPTS == 10
    assert best is not None
    assert (best.model, best.sample) == ("steady", "12/20")
    # A guarded-out model is still listed in the full table.
    assert "lucky" in [record.model for record in ranking.models]


def test_implement_tie_breaks_on_pr_yield_then_deliveries() -> None:
    # Same implement success; the higher PR yield wins.
    efficient = _model("efficient", runs=20, delivered=8, implement=(10, 20))
    busy = _model("busy", runs=40, delivered=8, implement=(20, 40))
    best = rank_models([busy, efficient], historical=True).rank(IMPLEMENTER)
    assert best is not None
    assert best.model == "efficient"
    # Same success and yield; more deliveries wins.
    more = _model("more", runs=20, delivered=4, implement=(10, 20))
    fewer = _model("fewer", runs=10, delivered=2, implement=(5, 10))
    winner = rank_models([fewer, more], historical=True).rank(IMPLEMENTER)
    assert winner is not None
    assert winner.model == "more"


def test_review_headline_uses_review_success_and_its_guard() -> None:
    sharp = _model("sharp", runs=12, review=(8, 10))
    busy = _model("busy", runs=40, review=(9, 12))
    thin = _model("thin", runs=40, review=(9, 9))
    best = rank_models([sharp, busy, thin], historical=True).rank(REVIEWER)
    assert best is not None
    assert best.model == "sharp"
    # Equal success: the larger sample wins.
    small = _model("small", runs=20, review=(5, 10))
    large = _model("large", runs=30, review=(10, 20))
    winner = rank_models([small, large], historical=True).rank(REVIEWER)
    assert winner is not None
    assert winner.model == "large"


def test_workhorse_ranks_by_pr_yield_then_finish_rate() -> None:
    best = _model("best", runs=20, delivered=11, failed=2)
    steady = _model("steady", runs=20, delivered=10, failed=1)
    rough = _model("rough", runs=20, delivered=10, failed=8)
    ranking = rank_models([rough, steady, best], historical=True)
    workhorse = ranking.rank(WORKHORSE)
    assert workhorse is not None
    assert workhorse.model == "best"
    assert workhorse.sample == "11/20"
    steadier = rank_models([rough, steady], historical=True).rank(WORKHORSE)
    assert steadier is not None
    assert steadier.model == "steady"


def test_failure_rates_split_throttle_quota_from_other_failures() -> None:
    record = _model("split", runs=20, failed=10, throttle=6, other=4)
    assert (record.throttle_rate, record.other_failure_rate) == (0.3, 0.2)
    # Evidence classes: quota and throttle are capacity; no_capacity is not
    # invented as throttle, so it stays with the other failures.
    assert _split_failures(
        {"provider_quota": 2, "provider_throttle": 3, "no_capacity": 4, "work_failure": 1}
    ) == (5, 5)


def test_paused_model_is_flagged_and_cannot_headline_live() -> None:
    paused = _model("paused-star", runs=50, delivered=40, implement=(30, 30), health="paused")
    healthy = _model("healthy", runs=50, delivered=10, implement=(10, 20), health="healthy")
    live = rank_models([paused, healthy], historical=False)
    assert live.historical is False
    live_best = live.rank(IMPLEMENTER)
    assert live_best is not None
    assert live_best.model == "healthy"
    assert {record.model: record.flagged for record in live.models} == {
        "paused-star": True,
        "healthy": False,
    }
    # Without live health there is no demotion, and the label says historical.
    past = rank_models([paused, healthy], historical=True)
    assert past.historical is True
    past_best = past.rank(IMPLEMENTER)
    assert past_best is not None
    assert past_best.model == "paused-star"


def test_no_qualifying_model_is_an_empty_ranking_not_a_crash() -> None:
    empty = rank_models([], historical=True)
    assert (empty.ranks, empty.models) == ((), ())
    small = _model("small", runs=5, delivered=2, implement=(2, 5), review=(3, 4))
    below = rank_models([small], historical=False)
    assert below.ranks == ()
    assert [record.model for record in below.models] == ["small"]
