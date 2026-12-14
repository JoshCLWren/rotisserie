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
