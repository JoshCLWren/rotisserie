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


def test_a_boost_puts_its_source_first_in_the_offer() -> None:
    """The assignment switches to the eager model's source; the model does not."""
    from factory_worker_slots import offer, resolve

    env = {
        "FACTORY_SLOTS_PER_PROVIDER": "2",
        boost.BOOSTS_VAR: json.dumps([{"source": "nvidia", "model": "sample/alpha"}]),
    }
    first = resolve(offer(0, env)[0], env)
    assert first.source == "nvidia"


def _go(*models: str) -> dict:
    def free() -> dict:
        return {
            "type": "chat",
            "capabilities": {"tools": {"supported": True}},
            "cost": {"text": {"input": {"price": 0, "cache": {}}, "output": {"price": 0}}},
        }

    return {"opencode-go": {"models": {model: free() for model in models}}}


def test_a_taken_boost_does_not_hold_the_assigned_source_hostage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from factory_model_failover import select_next_fleet

    monkeypatch.setenv(
        boost.BOOSTS_VAR,
        json.dumps([{"source": "opencode-free", "model": "subq-savant-1.4-free"}]),
    )
    catalogs = {
        "opencode-free": _go("subq-savant-1.4-free", "beam-contributor"),
        "nvidia": _catalog("meta/llama"),
    }
    selected = select_next_fleet(
        "1000000000041",
        "nvidia",
        {("opencode-free", "subq-savant-1.4-free")},
        set(),
        {},
        catalogs,
        set(catalogs),
    )
    assert selected["source"] == "nvidia"
    assert selected["model"] == "meta/llama"


def test_other_opencode_models_still_run_on_their_own_lane(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from factory_model_failover import select_next_fleet

    monkeypatch.setenv(
        boost.BOOSTS_VAR,
        json.dumps([{"source": "opencode-free", "model": "subq-savant-1.4-free"}]),
    )
    catalogs = {
        "opencode-free": _go("subq-savant-1.4-free", "beam-contributor", "iceman-contributor-free"),
        "nvidia": _catalog("meta/llama"),
    }
    selected = select_next_fleet(
        "1000000000042",
        "opencode-free",
        {("opencode-free", "subq-savant-1.4-free")},
        set(),
        {},
        catalogs,
        set(catalogs),
    )
    assert selected["source"] == "opencode-free"
    assert selected["model"] in {"beam-contributor", "iceman-contributor-free"}


def test_active_matches_the_shown_and_bare_model_id() -> None:
    """The console stores the shown provider/model ID; the runtime pair is bare."""
    env = {
        boost.BOOSTS_VAR: json.dumps(
            [{"source": "opencode-free", "model": "opencode-go/subq-savant-1.4-free"}]
        )
    }
    assert boost.is_boosted("opencode-free", "subq-savant-1.4-free", NOW, env)
    assert boost.is_boosted("opencode-free", "opencode-go/subq-savant-1.4-free", NOW, env)



def test_jev_chooses_only_among_a_boosted_source(monkeypatch: pytest.MonkeyPatch) -> None:
    """A boost is a directive: Jev sees it and chooses only among its workers."""
    import factory_jev_shadow as shadow
    from factory_worker_slots import worker_id

    nvidia = worker_id("nvidia", 0)
    opencode = worker_id("opencode-free", 0)
    monkeypatch.setenv(
        boost.BOOSTS_VAR,
        json.dumps([{"source": "opencode-free", "model": "subq-savant-1.4-free"}]),
    )
    seen: dict[str, object] = {}

    def choose(payload: dict, _key: str) -> dict:
        seen["criteria"] = set(payload["questions"]["next_action"]["criteria"])
        seen["evidence"] = payload["state"]["workers"]
        choice = next(iter(seen["criteria"]))
        return {
            "model": shadow.MODEL,
            "answers": {
                "next_action": {
                    "type": "choice",
                    "choice": choice,
                    "confidence": 0.9,
                    "probabilities": {choice: 1.0},
                }
            },
        }

    ordered, report = shadow.choose_worker_order(
        [nvidia, opencode], {"workers": []}, "key", client=choose
    )
    assert report["status"] == "chosen"
    assert ordered[0] == opencode
    assert seen["criteria"] == {opencode}
    assert seen["evidence"][nvidia]["boosted"] is False
    assert seen["evidence"][opencode]["boosted"] is True
