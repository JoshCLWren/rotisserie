"""Provider meter reads, cache behavior and the fail-open dispatch filter."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".github" / "scripts"))

import factory_provider_usage as usage_module  # noqa: E402
from tests.provider_budget_fakes import (  # noqa: E402
    CONTRIBUTOR_ALLOWANCE,
    PAID_ALLOWANCE,
    SECRET,
    Fake,
    chat_row,
    lane_catalog,
    routes,
    usage_body,
)


def test_classifies_go_and_zen_selectors() -> None:
    assert usage_module.provider_class("opencode-go/deepseek-v4.1-flash") == "go"
    assert usage_module.provider_class("opencode/gpt-6-luna") == "zen"
    with pytest.raises(usage_module.ProviderError):
        usage_module.provider_class("groq-free/llama")


def test_classification_uses_published_price_and_allowance_not_the_name() -> None:
    contributor = chat_row(price=0.1, cache=0.002, allowance=CONTRIBUTOR_ALLOWANCE)
    assert usage_module.classify_model(
        "opencode-go", chat_row(price=0.15, cache=0.003, allowance=PAID_ALLOWANCE)
    ) == "paid-go"
    # A "contributor" name is irrelevant: the published allowance makes it paid.
    assert usage_module.classify_model("opencode-go", contributor) == "paid-go"
    # Zero price with no published allowance is free, marker or not.
    assert usage_module.classify_model("opencode-go", chat_row()) == "free"
    assert usage_module.classify_model("opencode-go", chat_row(allowance=None)) == "free"


def test_zero_price_go_model_with_a_published_allowance_is_paid() -> None:
    assert usage_module.classify_model(
        "opencode-go", chat_row(price=0.0, allowance={"go": 15})
    ) == "paid-go"


def test_zen_and_other_providers_are_never_go_paid() -> None:
    # A marker-less zero-price Zen model such as big-pickle is Zen, not paid Go.
    assert usage_module.classify_model("opencode", chat_row()) == "zen"
    assert usage_module.classify_model(
        "opencode", chat_row(price=1.5, allowance=PAID_ALLOWANCE)
    ) == "zen"
    assert usage_module.classify_model("nvidia", chat_row(price=1.5)) == "other"


@pytest.mark.parametrize(
    "row",
    [
        None,
        {"type": "chat", "cost": {"text": {}}},
        {"type": "chat"},
        {"cost": {"text": {"input": {"price": "0"}, "output": {"price": 0}}}},
        chat_row(price=None),
    ],
)
def test_missing_price_metadata_is_unknown_and_never_paid(row: object) -> None:
    assert usage_module.classify_model("opencode-go", row) == "unknown"


def test_classify_catalog_reads_the_console_lane_shape() -> None:
    classes = usage_module.classify_catalog(lane_catalog(paid=True))
    assert classes["big-pickle"] == "zen"
    assert classes["muse-ember-1.1-free"] == "free"
    assert classes["subq-savant-1.4-free"] == "free"
    assert classes["deepseek-v4.1-flash"] == "paid-go"
    assert usage_module.classify_catalog({}) == {}
    assert usage_module.classify_catalog(None) == {}


def test_catalog_collision_keeps_the_go_class() -> None:
    """An id published by both providers takes the Go class the lane uses."""
    catalog = {
        "opencode-go": {"models": {"shared": chat_row(price=0.1, allowance={"go": 15})}},
        "opencode": {"models": {"shared": chat_row()}},
    }
    assert usage_module.classify_catalog(catalog)["shared"] == "paid-go"
    zen_only = {
        "opencode-go": {"models": {"free-shared": chat_row(allowance=None)}},
        "opencode": {"models": {"free-shared": chat_row()}},
    }
    assert usage_module.classify_catalog(zen_only)["free-shared"] == "free"


def test_meters_parse_skips_unrecognized_rows() -> None:
    payload = {
        "usage": {
            "rolling": {"status": "ok", "percent": 30, "resetsAt": "2026-12-13T18:00:00Z"},
            "weekly": {"status": "ok", "percent": 300, "resetsAt": "2026-12-15T00:00:00Z"},
            "monthly": {"status": "mystery", "percent": 10, "resetsAt": "2027-01-01T00:00:00Z"},
        }
    }
    assert usage_module.parse_meters(payload) == {
        "rolling": {"status": "ok", "percent": 30, "resets_at": "2026-12-13T18:00:00Z"}
    }
    with pytest.raises(usage_module.ProviderError):
        usage_module.parse_meters({"usage": {}})


def test_missing_credential_is_explicit_and_offline() -> None:
    fake = Fake(routes())
    result = usage_module.usage_section(env={}, get=fake)
    assert result["status"] == "missing"
    assert result["values"] == {}
    assert fake.calls == []


def test_ok_and_rate_limited_account_meters() -> None:
    ok = usage_module.usage_section(env={"OPENCODE_API_KEY": SECRET}, get=Fake(routes()))
    assert ok["status"] == "ok"
    assert set(ok["values"]) == set(usage_module.METERS)
    assert ok["values"]["rolling"]["resets_at"].endswith("Z")
    limited = usage_module.usage_section(
        env={"OPENCODE_API_KEY": SECRET},
        get=Fake(routes(
            (200, json.dumps(usage_body(status="rate-limited", percent=100)).encode())
        )),
    )
    assert limited["status"] == "rate-limited"
    assert limited["values"]["rolling"]["status"] == "rate-limited"


def test_expired_key_reports_expired() -> None:
    fake = Fake(routes((401, b'{"error":{"code":"api_key_expired"}}')))
    result = usage_module.usage_section(env={"OPENCODE_API_KEY": SECRET}, get=fake)
    assert result["status"] == "expired"
    assert result["values"] == {}
    assert "api_key_expired" in result["detail"]
    assert SECRET not in json.dumps(result)


def test_generic_401_is_expired_not_error() -> None:
    result = usage_module.usage_section(
        env={"OPENCODE_API_KEY": SECRET}, get=Fake(routes((401, b"denied")))
    )
    assert result["status"] == "expired"


@pytest.mark.parametrize(
    ("route", "fragment"),
    [
        ((500, b"boom"), "http 500"),
        ((200, b"not json"), "malformed JSON"),
        ((200, b'{"usage": "nope"}'), "unrecognized"),
        (usage_module.ProviderError("request timed out"), "timed out"),
        (usage_module.ProviderError("request failed"), "failed"),
    ],
)
def test_transport_and_parse_failures_are_explicit(route: object, fragment: str) -> None:
    result = usage_module.usage_section(
        env={"OPENCODE_API_KEY": SECRET}, get=Fake(routes(route))
    )
    assert result["status"] == "error"
    assert fragment in result["detail"]


def test_never_sends_or_prints_the_key_without_authorization() -> None:
    fake = Fake(routes())
    usage_module.usage_section(env={"OPENCODE_API_KEY": SECRET}, get=fake)
    url, headers, timeout = fake.calls[0]
    assert url == usage_module.USAGE_URL
    assert headers["Authorization"] == f"Bearer {SECRET}"
    assert timeout == usage_module.DEFAULT_TIMEOUT
    # Catalog reads are public metadata and carry no credential.
    catalog_fake = Fake(routes())
    usage_module.catalog("go", get=catalog_fake)
    assert "Authorization" not in catalog_fake.calls[0][1]


def test_cache_reuses_one_read_within_the_ttl(tmp_path: Path) -> None:
    fake = Fake(routes())
    cache = tmp_path / "cache.json"
    first = usage_module.Budget(
        env={"OPENCODE_API_KEY": SECRET}, get=fake, cache_file=cache, max_age=60,
        clock=lambda: 1000.0,
    )
    first.usage()
    second = usage_module.Budget(
        env={"OPENCODE_API_KEY": SECRET}, get=fake, cache_file=cache, max_age=60,
        clock=lambda: 1030.0,
    )
    assert second.usage()["status"] == "ok"
    assert len(fake.calls) == 1


def test_cache_refreshes_after_the_ttl(tmp_path: Path) -> None:
    fake = Fake(routes())
    cache = tmp_path / "cache.json"
    usage_module.Budget(
        env={"OPENCODE_API_KEY": SECRET}, get=fake, cache_file=cache, max_age=60,
        clock=lambda: 1000.0,
    ).usage()
    usage_module.Budget(
        env={"OPENCODE_API_KEY": SECRET}, get=fake, cache_file=cache, max_age=60,
        clock=lambda: 1200.0,
    ).usage()
    assert len(fake.calls) == 2


def test_cache_is_disabled_and_corruption_is_stale(tmp_path: Path) -> None:
    fake = Fake(routes())
    cache = tmp_path / "cache.json"
    for _ in range(2):
        usage_module.Budget(
            env={"OPENCODE_API_KEY": SECRET}, get=fake, cache_file=cache, max_age=0
        ).usage()
    assert len(fake.calls) == 2
    cache.write_text("{not json", encoding="utf-8")
    fresh = Fake(routes())
    usage_module.Budget(
        env={"OPENCODE_API_KEY": SECRET}, get=fresh, cache_file=cache, max_age=60
    ).usage()
    assert len(fresh.calls) == 1
