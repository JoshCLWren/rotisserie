"""An operator boost prefers one eager offer without stacking workers on it."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".github/scripts"))

import factory_model_boost as boost  # noqa: E402

NOW = 1_800_000_000


def test_parse_round_trips_and_serializes_only_stored_fields() -> None:
    raw = json.dumps(
        [{"source": "opencode-free", "model": "subq-savant-1.4-free", "until": NOW + 60}]
    )
    found = boost.parse(raw)
    assert [(item.source, item.model) for item in found] == [
        ("opencode-free", "subq-savant-1.4-free")
    ]
    assert boost.parse(boost.serialize(found)) == found
    assert boost.serialize(()) == ""


def test_active_keeps_a_boost_until_its_expiry() -> None:
    env = {
        boost.BOOSTS_VAR: json.dumps(
            [
                {"source": "opencode-free", "model": "subq-savant-1.4-free", "until": NOW + 10},
                {"source": "nvidia", "model": "expired-model", "until": NOW - 1},
                {"source": "groq-free", "model": "no-expiry"},
            ]
        )
    }
    active = boost.active(NOW, env)
    assert set(active) == {
        ("opencode-free", "subq-savant-1.4-free"),
        ("groq-free", "no-expiry"),
    }
    assert boost.is_boosted("opencode-free", "subq-savant-1.4-free", NOW, env)
    assert not boost.is_boosted("opencode-free", "subq-savant-1.4-free", NOW + 10, env)


def test_reads_the_repository_variables_envelope() -> None:
    env = {
        boost.REPO_VARS_ENV: json.dumps(
            {
                boost.BOOSTS_VAR: json.dumps(
                    [{"source": "opencode-free", "model": "subq-savant-1.4-free"}]
                )
            }
        )
    }
    assert "subq-savant-1.4-free" in {item.model for item in boost.snapshot(env)}


@pytest.mark.parametrize(
    "raw",
    [
        "not json",
        "{}",
        json.dumps([{"source": "opencode-free"}]),
        json.dumps([{"source": "*", "model": "x"}]),
        json.dumps(
            [
                {"source": "opencode-free", "model": "x"},
                {"source": "opencode-free", "model": "x"},
            ]
        ),
    ],
)
def test_malformed_lists_fail_closed(raw: str) -> None:
    with pytest.raises(boost.BoostError):
        boost.parse(raw)


def _catalog(*models: str) -> dict:
    return {"data": [{"id": model, "supported_parameters": ["tools"]} for model in models]}


def test_a_boosted_pair_overrides_its_cooldown_and_is_chosen(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from factory_model_failover import select_next

    candidates = [f"sample/model-{i}" for i in range(4)]
    monkeypatch.setenv(
        boost.BOOSTS_VAR,
        json.dumps([{"source": "nvidia", "model": candidates[2]}]),
    )
    selected = select_next(
        "nvidia", "567", set(), {"nvidia": [candidates[2]]}, catalog_json=_catalog(*candidates)
    )
    assert selected["model"] == candidates[2]


def test_a_boosted_source_is_tried_before_the_assigned_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from factory_model_failover import select_next_fleet

    catalog = _catalog("sample/alpha", "sample/beta")
    monkeypatch.setenv(
        boost.BOOSTS_VAR,
        json.dumps([{"source": "nvidia", "model": "sample/alpha"}]),
    )
    selected = select_next_fleet(
        "567",
        "orcarouter",
        set(),
        set(),
        {},
        {"nvidia": catalog, "orcarouter": catalog},
        {"nvidia", "orcarouter"},
    )
    assert selected["source"] == "nvidia"
    assert selected["model"] == "sample/alpha"
