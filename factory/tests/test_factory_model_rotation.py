"""Per-tick rotation fairness for model picks (issue #522).

Replaces hash-order/hash-seeded selection: over successive ticks with a
static eligible set, every member is picked before any repeats.
"""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".github/scripts"))

import factory_model_track_record as track  # noqa: E402
from factory_runtime_model_select import select  # noqa: E402

SOURCE = "nvidia"
PROVEN = "lab/proven"
WEAK = ("lab/weak-one", "lab/weak-two")
NEW = "lab/brand-new"


def window(completed: int, failed: int) -> dict:
    return {
        "runs": completed + failed,
        "completed": completed,
        "delivered": completed,
        "failed": failed,
        "idle": 0,
        "failures": {"work_failure": failed},
    }


def catalog(*models: str) -> dict:
    return {"data": [{"id": model} for model in models]}


@pytest.fixture
def history(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    def install(rows: dict[str, dict]) -> Path:
        stamp = datetime.now(UTC).isoformat()
        path = tmp_path / "stats.json"
        path.write_text(
            json.dumps(
                {
                    "generated_at": stamp,
                    "counts_generated_at": stamp,
                    "models": [
                        {"source": SOURCE, "model": model, "windows": {"7d": counts}}
                        for model, counts in rows.items()
                    ],
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setenv(track.FILE_ENV, str(path))
        monkeypatch.setenv(track.KIND_ENV, "")
        return path

    monkeypatch.delenv(track.FILE_ENV, raising=False)
    monkeypatch.delenv(track.KIND_ENV, raising=False)
    monkeypatch.delenv(track.PINNED_ENV, raising=False)
    return install


def test_rotation_visits_every_eligible_model_before_any_repeat(history) -> None:
    """Fairness/starvation bound: within len(set) successive ticks every
    eligible model is picked exactly once, then the cycle repeats in order."""
    history({})
    models = (PROVEN, *WEAK, NEW)
    first = [
        select(SOURCE, "7", catalog(*models), rotation=r)["model"]
        for r in range(len(models))
    ]
    assert set(first) == set(models)
    assert len(set(first)) == len(models)
    second = [
        select(SOURCE, "7", catalog(*models), rotation=len(models) + r)["model"]
        for r in range(len(models))
    ]
    assert second == first
    # Same tick, same worker, same eligible set (any input order): same pick.
    assert select(SOURCE, "7", catalog(*reversed(models)), rotation=3) == select(
        SOURCE, "7", catalog(*models), rotation=3
    )


def test_rotation_excludes_ineligible_models_and_spreads_concurrent_workers(history) -> None:
    history({"lab/zzzz-bad": window(0, 14)})
    models = ("lab/zzzz-bad", "lab/alpha", "lab/beta")
    picks = [
        select(SOURCE, "7", catalog(*models), rotation=r)["model"] for r in range(6)
    ]
    assert set(picks) == {"lab/alpha", "lab/beta"}
    assert "lab/zzzz-bad" not in picks
    # The uniform lane still names its reason (healthy pick with rotation
    # position observable), while proven-bad exhaustion stays a distinct
    # failure (see test_a_provider_with_only_proven_bad_models_has_no_pick).
    reason = select(SOURCE, "7", catalog(*models), rotation=0)["selection_reason"]
    assert reason.startswith("skipped 1 proven-bad; uniform: ")
    assert "rotation 2/2 at tick 0" in reason
    # Concurrent workers in one tick rotate to distinct models.
    spread = {
        select(SOURCE, str(w), catalog("lab/a", "lab/b", "lab/c", "lab/d"), rotation=0)["model"]
        for w in range(1, 5)
    }
    assert spread == {"lab/a", "lab/b", "lab/c", "lab/d"}


TRIED_ZERO_SHARE_ROWS = {
    # 20/40, 3/50 and 1/10: all tried (>= MIN_TRIALS, >0 successes) and none
    # proven bad (success rates 50%, 6% and 10%). Over the 400 Thompson draws
    # in shares() lab/mmm-mid wins none of them, so its pre-floor share is 0.
    "lab/aaa-strong": window(20, 20),
    "lab/mmm-mid": window(3, 47),
    "lab/zzz-weak": window(1, 9),
}
TRIED_ZERO_SHARE_MODELS = tuple(TRIED_ZERO_SHARE_ROWS)


def test_tried_model_with_zero_thompson_draws_keeps_a_nonzero_share_floor(history) -> None:
    """The reviewer scenario at the shares() level: a tried-but-weak model
    must not be estimated at exactly zero and then starve forever."""
    history(TRIED_ZERO_SHARE_ROWS)
    tried = {m: track.records()[(SOURCE, m)] for m in TRIED_ZERO_SHARE_MODELS}
    assert not any(record.proven_bad for record in tried.values())
    found = track.shares(SOURCE, tried)
    # One weighted cycle position in the worst case for >=2 tried models
    # (untried models spend EXPLORE_SHARE of the cycle first).
    floor = 1.0 / ((1.0 - track.EXPLORE_SHARE) * track.ROTATION_CYCLE)
    assert found["lab/mmm-mid"] == pytest.approx(floor)
    assert all(share >= floor for share in found.values())
    assert sum(found.values()) == pytest.approx(1.0)
    assert found["lab/aaa-strong"] <= track.HOT_MAX_SHARE


def test_cycle_slots_give_every_tried_model_a_position(history) -> None:
    from factory_weighted_rotation import cycle_slots

    # Zero-share models still own the minimum one position; the slot is
    # taken from the largest allocation so the total stays exact.
    assert cycle_slots({"a": 0.85, "b": 0.0, "c": 0.15}, 1000) == {"a": 849, "b": 1, "c": 150}
    # More tried models than positions in one cycle: the one-slot floor
    # window rotates by cycle, so every model is inside it within
    # ceil(len(models) / positions) cycles.
    weights = {"a": 0.6, "b": 0.3, "c": 0.1}
    seen = [
        {name for name, slots in cycle_slots(weights, 2, cycle_index).items() if slots}
        for cycle_index in range(2)
    ]
    assert seen == [{"a", "b"}, {"a", "c"}]


@pytest.mark.parametrize("extra_untried", [(), (NEW,)])
def test_tried_models_are_picked_within_one_rotation_cycle(history, extra_untried) -> None:
    """Starvation bound for the weighted (previously unseen) branch.

    A fixed worker steps one cycle position per tick, and every tried model
    owns at least one weighted position per ROTATION_CYCLE cycle, so within
    ROTATION_CYCLE ticks each tried model is picked at least once and the
    gap between its picks never exceeds ROTATION_CYCLE. The bound is tight:
    lab/mmm-mid owns exactly one weighted position, so it repeats exactly
    every ROTATION_CYCLE ticks. Proven-bad models are the only exclusion,
    and none of these rows is proven bad.
    """
    history(TRIED_ZERO_SHARE_ROWS)
    eligible = (*TRIED_ZERO_SHARE_MODELS, *extra_untried)
    picks = [
        track.pick(SOURCE, eligible, rotation=r, worker="7")[0]
        for r in range(2 * track.ROTATION_CYCLE)
    ]
    bound = track.ROTATION_CYCLE
    for model in eligible:
        seen = [i for i, picked in enumerate(picks) if picked == model]
        assert seen, f"{model} was never picked in {len(picks)} ticks"
        assert seen[0] < bound
        gaps = [later - earlier for earlier, later in zip(seen, seen[1:], strict=False)]
        assert gaps and max(gaps) <= bound, f"{model} starved for {max(gaps)} ticks"
    mid_seen = [i for i, picked in enumerate(picks) if picked == "lab/mmm-mid"]
    mid_gaps = [later - earlier for earlier, later in zip(mid_seen, mid_seen[1:], strict=False)]
    assert max(mid_gaps) == bound


@pytest.mark.parametrize("worker", ["abc", "-1", "7x"])
def test_pick_rejects_a_malformed_worker_instead_of_silently_using_zero(history, worker) -> None:
    history({})
    with pytest.raises(ValueError, match="worker"):
        track.pick(SOURCE, (PROVEN, NEW), rotation=0, worker=worker)


def test_explore_rotation_visits_every_untried_model_before_repeating(history) -> None:
    history({PROVEN: window(30, 10)})
    untried = ("lab/new-a", "lab/new-b", "lab/new-c")
    explored = [
        chosen["model"]
        for r in range(track.ROTATION_CYCLE)
        if (chosen := select(SOURCE, "7", catalog(PROVEN, *untried), rotation=r))["model"]
        in untried
    ]
    assert explored
    assert set(explored[: len(untried)]) == set(untried)
    assert len(set(explored[: len(untried)])) == len(untried)
