"""Trusted provider/model reservations keep concurrent workers off one pair."""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".github/scripts"))

core = importlib.import_module("factory_turso_core")
reservations = importlib.import_module("factory_turso_model_reservations")
selection = importlib.import_module("factory_model_reservation")


def _catalog(*models: str) -> dict:
    return {"data": [{"id": model, "supported_parameters": ["tools"]} for model in models]}


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FACTORY_STATE_SQLITE", str(tmp_path / "store.sqlite"))
    monkeypatch.delenv("FACTORY_TURSO_URL", raising=False)
    core.use_store(None)
    yield
    core.use_store(None)


def test_one_pair_serves_model_concurrency_claims_then_the_next_waits(store: None) -> None:
    """A model with spare capacity takes a second claim; the third waits for a slot."""
    repo, ttl = "acme/widgets", 600
    assert reservations.model_concurrency() == 2
    assert reservations.reserve(repo, "1", "claim-a", "nvidia", "model-a", ttl)
    assert reservations.reserve(repo, "2", "claim-b", "nvidia", "model-a", ttl)
    assert not reservations.reserve(repo, "3", "claim-c", "nvidia", "model-a", ttl)
    assert reservations.reserve(repo, "3", "claim-c", "nvidia", "model-b", ttl)
    assert reservations.active_pairs(repo) == {("nvidia", "model-a"), ("nvidia", "model-b")}

    assert core.store().batch([reservations.release_statement("claim-a")])
    assert reservations.reserve(repo, "4", "claim-d", "nvidia", "model-a", ttl)
    assert reservations.active_pairs(repo) == {("nvidia", "model-a"), ("nvidia", "model-b")}


def test_model_concurrency_setting_bounds_the_slots(
    store: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, ttl = "acme/widgets", 600
    monkeypatch.setenv("FACTORY_MODEL_CONCURRENCY", "1")
    assert reservations.reserve(repo, "1", "claim-a", "nvidia", "model-a", ttl)
    assert not reservations.reserve(repo, "2", "claim-b", "nvidia", "model-a", ttl)
    monkeypatch.setenv("FACTORY_MODEL_CONCURRENCY", "3")
    assert reservations.reserve(repo, "2", "claim-b", "nvidia", "model-a", ttl)
    assert reservations.reserve(repo, "3", "claim-c", "nvidia", "model-a", ttl)
    assert not reservations.reserve(repo, "4", "claim-d", "nvidia", "model-a", ttl)


def test_a_legacy_key_reservation_still_blocks_slot_zero(store: None) -> None:
    """Rows written before concurrent slots existed keep excluding the pair."""
    repo, ttl = "acme/widgets", 600
    legacy = reservations.reservation_key(repo, "nvidia", "model-a")
    assert legacy == '["acme/widgets","nvidia","model-a"]'
    assert reservations.reservation_key(repo, "nvidia", "model-a", 1) == (
        '["acme/widgets","nvidia","model-a",1]'
    )
    assert reservations.reserve(repo, "1", "claim-a", "nvidia", "model-a", ttl)
    # Slot 0 is taken by the legacy-shaped key, so only slot 1 is free.
    rows = core.store().batch([reservations.reserve_statement(
        repo, "2", "claim-b", "nvidia", "model-a", ttl, slot=0
    )])[0]
    assert rows == []


def test_source_wide_reservation_is_exclusive_with_exact_pairs(store: None) -> None:
    repo, ttl = "acme/widgets", 600
    assert reservations.reserve(repo, "1", "claim-a", "kilo-auto", "*", ttl)
    assert not reservations.reserve(repo, "2", "claim-b", "kilo-auto", "kilo/model", ttl)
    assert core.store().batch([reservations.release_statement("claim-a")])
    assert reservations.reserve(repo, "2", "claim-b", "kilo-auto", "kilo/model", ttl)
    assert not reservations.reserve(repo, "3", "claim-c", "kilo-auto", "*", ttl)


def test_renewal_extends_only_the_claim(store: None) -> None:
    repo, ttl = "acme/widgets", 60
    assert reservations.reserve(repo, "1", "claim-a", "nvidia", "model-a", ttl)
    before = reservations.active(repo)[0]["expires_at"]
    assert core.store().batch([reservations.renew_statement("claim-a", 600)])
    after = reservations.active(repo)[0]["expires_at"]
    assert after > before


def test_selection_uses_assigned_source_and_reserves_distinct_pairs(
    store: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalogs = {"nvidia": _catalog("sample/a", "sample/b")}
    monkeypatch.setattr(selection, "discover_fleet_catalogs", lambda *a, **k: catalogs)
    first = selection.reserve_pairs(
        repo="acme/widgets", worker="1", claim_id="claim-a", source="nvidia",
        fleet_sources=["nvidia"], exclusions={}, authors=[], catalog_cache=Path("/tmp/x"),
        count=1,
    )
    second = selection.reserve_pairs(
        repo="acme/widgets", worker="2", claim_id="claim-b", source="nvidia",
        fleet_sources=["nvidia"], exclusions={}, authors=[], catalog_cache=Path("/tmp/x"),
        count=1,
    )
    assert first[0]["source"] == "nvidia"
    assert second[0]["source"] == "nvidia"
    assert first[0]["model"] != second[0]["model"]


def test_openrouter_worker_reserves_openrouter_model(
    store: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalogs = {"openrouter-free": _catalog("sample/free-a:free", "sample/free-b:free")}
    monkeypatch.setattr(selection, "discover_fleet_catalogs", lambda *a, **k: catalogs)
    pairs = selection.reserve_pairs(
        repo="acme/widgets", worker="1", claim_id="claim-a", source="openrouter-free",
        fleet_sources=["openrouter-free"], exclusions={}, authors=[], catalog_cache=Path("/tmp/x"),
        count=1,
    )
    assert pairs[0]["source"] == "openrouter-free"
    assert pairs[0]["model"].endswith(":free")


def test_source_without_catalog_reserves_a_source_wide_slot(
    store: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(selection, "discover_fleet_catalogs", lambda *a, **k: {})
    pairs = selection.reserve_pairs(
        repo="acme/widgets", worker="1", claim_id="claim-a", source="kilo-auto",
        fleet_sources=["kilo-auto"], exclusions={}, authors=[], catalog_cache=Path("/tmp/x"),
        count=1,
    )
    assert pairs == [
        {"mode": "source", "source": "kilo-auto", "model": "*", "runtime_model": ""}
    ]
    with pytest.raises(RuntimeError):
        selection.reserve_pairs(
            repo="acme/widgets", worker="2", claim_id="claim-b", source="kilo-auto",
            fleet_sources=["kilo-auto"], exclusions={}, authors=[], catalog_cache=Path("/tmp/x"),
            count=1,
        )


def test_retried_preparation_reuses_its_own_reserved_list(
    store: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalogs = {"nvidia": _catalog("sample/a", "sample/b")}
    monkeypatch.setattr(selection, "discover_fleet_catalogs", lambda *a, **k: catalogs)
    first = selection.reserve_pairs(
        repo="acme/widgets", worker="1", claim_id="claim-a", source="nvidia",
        fleet_sources=["nvidia"], exclusions={}, authors=[], catalog_cache=Path("/tmp/x"),
    )
    second = selection.reserve_pairs(
        repo="acme/widgets", worker="1", claim_id="claim-a", source="nvidia",
        fleet_sources=["nvidia"], exclusions={}, authors=[], catalog_cache=Path("/tmp/x"),
    )
    assert [
        (item["source"], item["model"], item["runtime_model"]) for item in second
    ] == [(item["source"], item["model"], item["runtime_model"]) for item in first]
    assert len(second) == 2


def test_pinned_provider_auto_model_reserves_only_that_source(
    store: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalogs = {
        "nvidia": _catalog("sample/nvidia-a"),
        "openrouter-free": _catalog("sample/free-a:free"),
    }
    monkeypatch.setattr(selection, "discover_fleet_catalogs", lambda *a, **k: catalogs)
    pairs = selection.reserve_pairs(
        repo="acme/widgets", worker="1", claim_id="claim-a", source="openrouter-free",
        fleet_sources=["openrouter-free", "nvidia"], exclusions={}, authors=[],
        requested_provider="nvidia", catalog_cache=Path("/tmp/x"), count=1,
    )
    assert pairs[0]["source"] == "nvidia"


@pytest.mark.parametrize("cap", [1, 2])
def test_sequential_auto_reservation_can_share_the_only_pair(store, monkeypatch, cap):
    monkeypatch.setenv("FACTORY_MODEL_CONCURRENCY", str(cap))
    catalogs = {"nvidia": _catalog("sample/only")}
    monkeypatch.setattr(selection, "discover_fleet_catalogs", lambda *a, **k: catalogs)
    options = dict(
        repo="acme/widgets", source="nvidia", fleet_sources=["nvidia"],
        exclusions={}, authors=[], count=1,
    )
    for i in range(cap):
        pairs = selection.reserve_pairs(worker=str(i + 1), claim_id=f"claim-{i}", **options)
        assert [(row["mode"], row["model"]) for row in pairs] == [("exact", "sample/only")]
    with pytest.raises(RuntimeError, match="no provider/model pair could be reserved"):
        selection.reserve_pairs(worker="3", claim_id="claim-full", **options)
    assert len(reservations.active("acme/widgets")) == cap


def test_lowered_cap_counts_claims_in_higher_slots(store, monkeypatch):
    repo = "acme/widgets"
    monkeypatch.setenv("FACTORY_MODEL_CONCURRENCY", "2")
    assert reservations.reserve(repo, "1", "slot-zero", "nvidia", "sample/only", 600)
    assert not reservations.reserve(repo, "1", "slot-zero", "nvidia", "sample/only", 600)
    assert reservations.reserve(repo, "2", "slot-one", "nvidia", "sample/only", 600)
    assert core.store().batch([reservations.release_statement("slot-zero")])
    monkeypatch.setenv("FACTORY_MODEL_CONCURRENCY", "1")
    assert not reservations.reserve(repo, "3", "replacement", "nvidia", "sample/only", 600)
    assert core.store().batch([reservations.release_statement("slot-one")])
    assert reservations.reserve(repo, "3", "replacement", "nvidia", "sample/only", 600)
