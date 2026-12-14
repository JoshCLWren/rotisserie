"""Worker identity is independent of live provider/model catalogs."""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".github/scripts"))
SLOTS = importlib.import_module("factory_worker_slots")


def test_provider_additions_do_not_renumber_existing_sources() -> None:
    existing = SLOTS.sources()
    source = existing[0]
    first = SLOTS.worker_id(source, 0)
    assert first == SLOTS.worker_id(source, 0)
    assert first.isdecimal()
    assert int(first) > 1_000_000_000
    assert SLOTS.resolve(first, {"FACTORY_SLOTS_PER_PROVIDER": "2"}).source == source


def test_slots_are_unique_and_model_agnostic() -> None:
    all_slots = SLOTS.slots({"FACTORY_SLOTS_PER_PROVIDER": "3"})
    assert len(all_slots) == 3 * len(SLOTS.sources())
    assert len({item.worker for item in all_slots}) == len(all_slots)
    assert {item.source for item in all_slots} == set(SLOTS.sources())
    assert all("model" not in item.as_record() for item in all_slots)


def test_source_diverse_offer_and_rotation() -> None:
    env = {"FACTORY_SLOTS_PER_PROVIDER": "2"}
    first, second = SLOTS.offer(0, env), SLOTS.offer(1, env)
    assert set(first) == set(second)
    assert first != second
    offered = SLOTS.offered_sources(env)
    sources = {SLOTS.resolve(worker, env).source for worker in first[: len(offered)]}
    assert len(sources) == len(offered)


def test_bounded_offer_is_a_fetch_bound_not_a_filter_window() -> None:
    """99 slots must not send thousands of pairs through eligibility reads.

    The limit only bounds the fetch; downstream filters run over the whole
    fetched window before any cap (see test_factory_dispatch_caps).
    """
    env = {"FACTORY_SLOTS_PER_PROVIDER": "99"}
    offered = SLOTS.offered_sources(env)
    full = SLOTS.offer(0, env)
    assert len(full) == 99 * len(offered)

    bounded = SLOTS.offer(0, env, limit=len(offered) + 3)
    assert len(bounded) == len(offered) + 3
    assert bounded == full[: len(offered) + 3]
    assert {SLOTS.resolve(worker, env).source for worker in bounded[: len(offered)]} == set(offered)
    assert SLOTS.offer(len(offered), env, limit=len(offered)) != SLOTS.offer(
        0, env, limit=len(offered)
    )


def test_dispatch_fetches_generously_then_filters_then_caps() -> None:
    workflow = (
        Path(__file__).resolve().parents[2] / ".github/workflows/fixed-model-factory-dispatch.yml"
    ).read_text()
    assert workflow.count('offer --tick "${GITHUB_RUN_NUMBER:-0}"') == 2
    assert workflow.count("--limit 200") == 2
    assert workflow.count('--limit "$((max_per_tick * 3))"') == 0
    assert workflow.count('--limit "$((source_count * 3))"') == 0
    assert SLOTS.OFFER_FETCH_LIMIT == 200
    # Per-source caps run after ranking and before either global ceiling.
    assert workflow.count("factory_dispatch_caps.py filter") == 2
    caps_at = workflow.index("factory_dispatch_caps.py filter")
    rank_at = workflow.index("factory_state_operations.py rank")
    tick_cap_at = workflow.index('jq -c --argjson cap "$max_per_tick"')
    assert rank_at < caps_at < tick_cap_at


def test_disabled_native_source_does_not_consume_offer_or_rotation(monkeypatch) -> None:
    """An explicitly gated source stays out of the offer while it is off."""
    monkeypatch.delenv("FACTORY_OMNIROUTE_ENABLED", raising=False)
    env = {"FACTORY_SLOTS_PER_PROVIDER": "2"}
    assert "omniroute-free" not in SLOTS.offered_sources(env)
    offered = SLOTS.offer(0, env)
    assert offered
    assert all(SLOTS.resolve(worker, env).source != "omniroute-free" for worker in offered)


def test_enabled_native_source_keeps_its_offer_and_rotation(monkeypatch) -> None:
    """Explicitly enabling OmniRoute restores its source slots unchanged."""
    env = {
        "FACTORY_SLOTS_PER_PROVIDER": "2",
        "FACTORY_OMNIROUTE_ENABLED": "on",
    }
    assert "omniroute-free" in SLOTS.offered_sources(env)
    offered = SLOTS.offer(0, env)
    assert any(SLOTS.resolve(worker, env).source == "omniroute-free" for worker in offered)


def test_invalid_slots_do_not_resolve() -> None:
    env = {"FACTORY_SLOTS_PER_PROVIDER": "2"}
    with pytest.raises(ValueError):
        SLOTS.resolve("42", env)
    with pytest.raises(ValueError):
        SLOTS.worker_id("not-a-real-provider", 0)
    with pytest.raises(ValueError):
        SLOTS.slot_count({"FACTORY_SLOTS_PER_PROVIDER": "0"})
    with pytest.raises(ValueError):
        SLOTS.slot_count({"FACTORY_SLOTS_PER_PROVIDER": "invalid"})
