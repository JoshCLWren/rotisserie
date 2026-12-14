"""Existing OpenCode factory worker uses the Go workspace, not Zen credits."""
from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".github/scripts"))

from factory_dispatch_credential_filter import source_requirements  # noqa: E402
from factory_model_failover import (  # noqa: E402
    ExhaustedCandidatesError,
    select_next,
    select_next_fleet,
)
from factory_opencode_go import GoCatalogError, catalog, choose, free_models  # noqa: E402


def sample() -> dict:
    def model(inp=0, out=0, *, tools=True, kind="chat", cache=None):
        return {
            "type": kind,
            "capabilities": {"tools": {"supported": tools}},
            "cost": {"text": {"input": {"price": inp, "cache": cache or {}},
                              "output": {"price": out}}},
        }
    return {
        "opencode": {"models": {"zen-paid": model(4, 15)}},
        "opencode-go": {"models": {
            "hy4-flash-free": model(),
            "other-free": model(),
            "paid-go": model(1, 5),
            "cache-charged": model(cache={"write": 0.3}),
            "unpriced": {"type": "chat"},
            "no-tools": model(tools=False),
            "embed": model(kind="embedding"),
        }},
    }


def test_go_auto_selection_gives_each_worker_slot_its_own_model():
    assert free_models(sample()) == ["hy4-flash-free", "other-free"]
    picks = {
        choose(sample(), worker)["model"]
        for worker in ("1000000000041", "1000000000042")
    }
    assert picks == {"hy4-flash-free", "other-free"}
    selected = choose(sample(), "1000000000041")
    assert selected == choose(sample(), "1000000000041")
    assert selected["source"] == "opencode-free"  # Preserve durable leases.
    assert selected["runtime_model"] == f"opencode-go/{selected['model']}"


def test_go_rotation_visits_every_model_before_repeating_for_one_worker():
    """Per-tick rotation: one worker cycles all eligible models before a
    repeat, and the same tick/worker pick is deterministic."""
    worker = "1000000000041"
    first = [choose(sample(), worker, rotation=r)["model"] for r in range(2)]
    assert set(first) == {"hy4-flash-free", "other-free"}
    again = [choose(sample(), worker, rotation=2 + r)["model"] for r in range(2)]
    assert again == first
    assert choose(sample(), worker, rotation=5) == choose(sample(), worker, rotation=5)
    assert "rotation offset" in choose(sample(), worker, rotation=5)["selection_reason"]


def test_one_proven_go_model_spreads_consecutive_slots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One proven model must not take every concurrent OpenCode Go slot."""
    now = datetime.now(UTC).isoformat()
    stats = tmp_path / "go-stats.json"
    stats.write_text(
        json.dumps(
            {
                "generated_at": now,
                "counts_generated_at": now,
                "models": [
                    {
                        "source": "opencode-free",
                        "model": "hy4-flash-free",
                        "windows": {
                            "7d": {
                                "completed": 30,
                                "failed": 10,
                                "delivered": 30,
                                "failures": {"work_failure": 10},
                            }
                        },
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("FACTORY_TRACK_RECORD_FILE", str(stats))
    monkeypatch.setenv("FACTORY_ACTION_KIND", "")
    picks = {
        choose(sample(), worker)["model"]
        for worker in ("1000000000041", "1000000000042")
    }
    assert picks == {"hy4-flash-free", "other-free"}


def free_model() -> dict:
    return {
        "type": "chat",
        "capabilities": {"tools": {"supported": True}},
        "cost": {"text": {"input": {"price": 0, "cache": {}}, "output": {"price": 0}}},
    }


def test_big_pickle_is_available_from_the_opencode_provider() -> None:
    payload = sample()
    payload["opencode"]["models"]["big-pickle"] = free_model()
    assert "big-pickle" in free_models(payload)
    selected = choose(payload, "41", required_model="opencode/big-pickle")
    assert selected["provider"] == "opencode"
    assert selected["runtime_model"] == "opencode/big-pickle"


def test_opencode_provider_free_models_use_the_same_catalog() -> None:
    """One console token exposes both `opencode` and `opencode-go` free models."""
    payload = sample()
    payload["opencode"]["models"]["zen-free"] = free_model()
    assert free_models(payload) == ["hy4-flash-free", "other-free", "zen-free"]
    picks = {
        choose(payload, worker)["runtime_model"]
        for worker in ("1000000000041", "1000000000042", "1000000000043")
    }
    assert "opencode/zen-free" in picks
    assert "opencode-go/hy4-flash-free" in picks
    assert "opencode-go/other-free" in picks
    exact = choose(payload, "41", required_model="opencode/zen-free")
    assert exact["provider"] == "opencode"
    assert exact["runtime_model"] == "opencode/zen-free"


def test_exact_go_model_pin_still_works() -> None:
    selected = choose(sample(), "41", required_model="opencode-go/hy4-flash-free")
    assert selected["provider"] == "opencode-go"
    assert selected["runtime_model"] == "opencode-go/hy4-flash-free"


def test_other_zero_cost_go_models_survive_exact_model_cooldown():
    picked = choose(sample(), "41", excluded={"hy4-flash-free"})
    assert picked["runtime_model"] == "opencode-go/other-free"
    with pytest.raises(GoCatalogError):
        choose(sample(), "41", excluded={"hy4-flash-free", "other-free"})
    picked = select_next("opencode-free", "41", set(),
                         {"opencode-free": ["hy4-flash-free"]}, catalog_json=sample())
    assert picked["model"] == "other-free"
    with pytest.raises(ExhaustedCandidatesError):
        select_next("opencode-free", "41", set(),
                    {"opencode-free": ["hy4-flash-free", "other-free"]},
                    catalog_json=sample())


def test_zen_key_is_not_go_key_and_worker_requires_named_go_secret():
    assert source_requirements("opencode-free") == ("FACTORY_HAS_OPENCODE_GO_CLIENT_ID",)
    with pytest.raises(GoCatalogError, match="missing"):
        catalog({"OPENCODE_ZEN_API_KEY": "only-zen", "OPENCODE_GO_API_KEY": ""})
    workflow = (ROOT.parent / ".github/workflows/free-model-factory-run.yml").read_text()
    assert "OPENCODE_GO_CLIENT_ID: ${{ secrets.OPENCODE_GO_CLIENT_ID }}" in workflow
    assert "Exchange GitHub OIDC for OpenCode Go" in workflow
    assert "OPENCODE_GO_API_KEY" not in workflow
    assert "secrets.OPENCODE_ZEN_API_KEY" not in workflow
    assert "secrets.OPENCODE_API_KEY" not in workflow


def test_assigned_source_precedes_opencode_and_opencode_still_falls_back():
    pools = {"opencode-free": sample(), "nvidia": {"data": [{"id": "sample/backup"}]}}
    # The worker's assigned source gets the first chance. It is not overridden
    # by the OpenCode Go free lane.
    picked = select_next_fleet("41", "nvidia", set(), set(), {}, pools,
                               set(pools), proven=set())
    assert picked["source"] == "nvidia"
    assert picked["model"] == "sample/backup"
    # OpenCode remains a real fallback when the assigned source is blocked.
    picked = select_next_fleet("41", "nvidia", set(), {"nvidia"}, {}, pools,
                               set(pools), proven=set())
    assert picked["source"] == "opencode-free"
    assert picked["runtime_model"] in {"opencode-go/hy4-flash-free", "opencode-go/other-free"}
    # And it is still selected when it is the only admitted source.
    assert select_next_fleet("41", "nvidia", set(), set(), {}, pools,
                             {"opencode-free"}, proven=set())["source"] == "opencode-free"


def test_authenticated_catalog_accepts_opencode_without_go_provider(monkeypatch):
    class Response:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *_): return False
        def read(self, _): return b'{"opencode":{"models":{}}}'

    monkeypatch.setattr("factory_opencode_go.urllib.request.urlopen",
                        lambda *_args, **_kwargs: Response())
    assert catalog({"OPENCODE_API_KEY": "dummy-test-key"}) == {"opencode": {"models": {}}}


def test_authenticated_catalog_rejects_a_catalog_without_opencode_or_go(monkeypatch):
    class Response:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *_): return False
        def read(self, _): return b'{"other":{"models":{}}}'

    monkeypatch.setattr("factory_opencode_go.urllib.request.urlopen",
                        lambda *_args, **_kwargs: Response())
    with pytest.raises(GoCatalogError, match="catalog"):
        catalog({"OPENCODE_API_KEY": "dummy-test-key"})


def test_a_boosted_offer_wins_the_free_lane(monkeypatch: pytest.MonkeyPatch) -> None:
    """An eager offer is tried before the per-slot spread, not after it."""
    from factory_model_boost import active

    payload = sample()
    payload["opencode-go"]["models"]["subq-free"] = free_model()
    monkeypatch.setenv(
        "FACTORY_BOOSTED_MODELS",
        json.dumps([{"source": "opencode-free", "model": "subq-free"}]),
    )
    boosted = {model for _source, model in active()}
    picks = {
        choose(payload, worker, boosted=boosted)["model"]
        for worker in ("1000000000041", "1000000000042", "1000000000043")
    }
    assert picks == {"subq-free"}
