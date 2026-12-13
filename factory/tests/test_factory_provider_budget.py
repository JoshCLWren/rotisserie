"""Provider-budget CLI, cache and dispatch-filter behavior."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".github" / "scripts"))

import factory_provider_budget as budget_module  # noqa: E402
import factory_provider_usage as usage_module  # noqa: E402
from factory_model_failover import ExhaustedCandidatesError, select_next  # noqa: E402

SECRET = "sk-live-8f4b1d-never-print"

GO_CATALOG = {
    "object": "list",
    "data": [
        {
            "id": "deepseek-v4.1-flash",
            "type": "chat",
            "go": {"monthly_usage": {"go": 100, "go-plus": 200, "go-teams": 105}},
        },
        {"id": "muse-ember-1.1-free", "type": "chat", "go": {"training": False}},
        {"id": "subq-savant-1.4-free", "type": "chat", "go": {}},
    ],
}

ZEN_CATALOG = {
    "object": "list",
    "data": [
        {"id": "gpt-6-luna", "type": "chat", "cost": {"text": {}}},
        {"id": "deepseek-v4.1-flash-free", "type": "chat", "cost": {"text": {}}},
    ],
}


def usage_body(*, status: str = "ok", percent: int = 30) -> dict:
    return {
        "usage": {
            "rolling": {
                "status": status, "percent": percent,
                "resetsAt": "2026-12-13T18:00:00.000Z",
            },
            "weekly": {
                "status": "ok", "percent": 50,
                "resetsAt": "2026-12-15T00:00:00.000Z",
            },
            "monthly": {
                "status": "ok", "percent": 40,
                "resetsAt": "2027-01-01T00:00:00.000Z",
            },
        }
    }


class Fake:
    """Route-map HTTP layer; records every request for offline assertions."""

    def __init__(self, routes: dict[str, object]) -> None:
        self.routes = routes
        self.calls: list[tuple[str, dict[str, str], float]] = []

    def __call__(self, url: str, headers: object, timeout: float) -> tuple[int, bytes]:
        self.calls.append((url, dict(headers), timeout))  # type: ignore[arg-type]
        value = self.routes[url]
        if isinstance(value, Exception):
            raise value
        status, body = value  # type: ignore[misc]
        return int(status), body


def routes(usage: object = None, *, go: object = None, zen: object = None) -> dict[str, object]:
    def row(value: object, default: dict) -> object:
        return value if value is not None else (200, json.dumps(default).encode())

    return {
        usage_module.USAGE_URL: usage if usage is not None
        else (200, json.dumps(usage_body()).encode()),
        usage_module.CATALOG_URLS["go"]: row(go, GO_CATALOG),
        usage_module.CATALOG_URLS["zen"]: row(zen, ZEN_CATALOG),
    }


def section(status: str) -> dict:
    values = {} if status != "ok" else {
        name: {"status": "ok", "percent": 10, "resets_at": "2026-12-13T18:00:00Z"}
        for name in usage_module.METERS
    }
    return {"status": status, "detail": None if status == "ok" else status,
            "observed_at": "2026-12-13T17:00:00Z", "values": values}


class FakeBudget:
    def __init__(self, value: dict) -> None:
        self.value = value

    def usage(self) -> dict:
        return self.value


def blocked(*meters: str) -> dict:
    values = {
        name: {
            "status": "rate-limited" if name in meters else "ok",
            "percent": 100 if name in meters else 20,
            "resets_at": "2026-12-13T18:00:00Z",
        }
        for name in usage_module.METERS
    }
    return {"status": "rate-limited", "detail": None,
            "observed_at": "2026-12-13T17:00:00Z", "values": values}


def test_classifies_go_and_zen_selectors() -> None:
    assert usage_module.provider_class("opencode-go/deepseek-v4.1-flash") == "go"
    assert usage_module.provider_class("opencode/gpt-6-luna") == "zen"
    with pytest.raises(usage_module.ProviderError):
        usage_module.provider_class("groq-free/llama")


def test_free_promo_classification_uses_markers_and_missing_allowance() -> None:
    markers = [
        "opencode-go/muse-ember-1.1-free",
        "opencode-go/subq-savant-1.4-free",
        "opencode-go/iceman-contributor-free",
        "opencode-go/beam-contributor",
    ]
    assert all(usage_module.is_free_promo(model) for model in markers)
    assert not usage_module.is_free_promo("opencode-go/deepseek-v4.1-flash")
    # A Go row without a published monthly usage is still free-promo.
    assert usage_module.is_free_promo("opencode-go/unknown-model", {})
    assert not usage_module.is_free_promo(
        "opencode-go/unknown-model", {"monthly_usage": {"go": 10}}
    )
    # Zen free models are not part of the Go allowance question at all.
    assert not usage_module.is_free_promo("opencode/deepseek-v4.1-flash-free")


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


def test_model_record_joins_published_allowance_per_plan() -> None:
    row = GO_CATALOG["data"][0]
    go_meta = row["go"]
    wide = budget_module.model_record(
        "opencode-go/deepseek-v4.1-flash",
        meters=section("ok"),
        row={"go": go_meta},
        plan="go-plus",
    )
    assert wide["monthly_limit_usd"] == 200
    assert wide["monthly_limit_by_plan"] == {"go": 100, "go-plus": 200, "go-teams": 105}
    assert wide["consumption"] == "unknown"
    assert wide["usable"] == "usable"
    assert wide["applicable_meters"] == list(usage_module.METERS)
    narrow = budget_module.model_record(
        "opencode-go/deepseek-v4.1-flash", meters=section("ok"), row={"go": go_meta}, plan="go"
    )
    assert narrow["monthly_limit_usd"] == 100


def test_zen_model_reports_unknown_rather_than_zero() -> None:
    record = budget_module.model_record(
        "opencode/gpt-6-luna",
        meters=blocked("rolling"),
        row=ZEN_CATALOG["data"][0],
        plan="go",
    )
    assert record["usable"] == "unknown"
    assert record["monthly_limit_usd"] is None
    assert record["consumption"] == "unknown"
    assert record["applicable_meters"] == []
    assert "not published" in record["reason"]


def test_free_promo_model_stays_usable_while_meters_are_rate_limited() -> None:
    record = budget_module.model_record(
        "opencode-go/muse-ember-1.1-free",
        meters=blocked("weekly"),
        row=GO_CATALOG["data"][1],
        plan="go",
    )
    assert record["free_promo"] is True
    assert record["usable"] == "usable"
    assert record["applicable_meters"] == []
    assert record["monthly_limit_usd"] is None


def test_paid_model_is_blocked_and_names_the_meter_and_reset() -> None:
    record = budget_module.model_record(
        "opencode-go/deepseek-v4.1-flash",
        meters=blocked("weekly"),
        row=GO_CATALOG["data"][0],
        plan="go",
    )
    assert record["usable"] == "blocked"
    assert "weekly" in record["reason"]
    assert "2026-12-13T18:00:00Z" in record["reason"]


def test_paid_model_is_unknown_when_meters_are_unavailable() -> None:
    for status in ("missing", "expired", "error"):
        record = budget_module.model_record(
            "opencode-go/deepseek-v4.1-flash",
            meters=section(status),
            row=GO_CATALOG["data"][0],
            plan="go",
        )
        assert record["usable"] == "unknown"
        assert status in record["reason"]


def test_report_schema_shape_and_all_scope(tmp_path: Path) -> None:
    budget = usage_module.Budget(
        env={"OPENCODE_API_KEY": SECRET}, get=Fake(routes()), max_age=0,
        cache_file=tmp_path / "cache.json",
    )
    payload = budget_module.report(
        ["opencode-go/deepseek-v4.1-flash"], want_all=False, budget=budget, plan="go"
    )
    assert payload["schema_version"] == budget_module.SCHEMA_VERSION
    assert set(payload) == {"schema_version", "generated_at", "plan", "meters", "models", "notes"}
    assert payload["generated_at"].endswith("Z")
    assert payload["models"][0]["runtime_model"] == "opencode-go/deepseek-v4.1-flash"
    assert len(payload["notes"]) == 3
    everything = budget_module.report([], want_all=True, budget=budget, plan="go")
    providers = {model["provider"] for model in everything["models"]}
    assert providers == {"go", "zen"}
    assert len(everything["models"]) == len(GO_CATALOG["data"]) + len(ZEN_CATALOG["data"])


def cli(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    fake: Fake,
    *args: str,
    key: str | None = SECRET,
) -> int:
    if key is None:
        monkeypatch.delenv("OPENCODE_API_KEY", raising=False)
    else:
        monkeypatch.setenv("OPENCODE_API_KEY", key)
    monkeypatch.setattr(usage_module, "http_get", fake)
    return budget_module.main([
        *args, "--cache", str(tmp_path / "cache.json"), "--max-age", "0",
    ])


def test_cli_targeted_json_exits_zero_and_never_prints_the_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = cli(
        monkeypatch, tmp_path, Fake(routes()),
        "--model", "opencode-go/deepseek-v4.1-flash", "--json",
    )
    out = capsys.readouterr().out
    assert code == 0
    payload = json.loads(out)
    assert payload["models"][0]["usable"] == "usable"
    assert SECRET not in out


def test_cli_blocked_exit_two(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = cli(
        monkeypatch, tmp_path,
        Fake(routes((200, json.dumps(usage_body(status="rate-limited", percent=100)).encode()))),
        "--model", "opencode-go/deepseek-v4.1-flash", "--json",
    )
    assert code == budget_module.EXIT_BLOCKED
    assert json.loads(capsys.readouterr().out)["models"][0]["usable"] == "blocked"


def test_cli_missing_key_exit_three(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = cli(
        monkeypatch, tmp_path, Fake(routes()),
        "--model", "opencode-go/deepseek-v4.1-flash", "--json", key=None,
    )
    assert code == budget_module.EXIT_CREDENTIAL
    assert json.loads(capsys.readouterr().out)["meters"]["status"] == "missing"


def test_cli_endpoint_and_parse_errors_exit_four(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    malformed = cli(
        monkeypatch, tmp_path, Fake(routes((200, b"{oops"))),
        "--model", "opencode-go/deepseek-v4.1-flash", "--json",
    )
    assert malformed == budget_module.EXIT_ERROR
    catalog_missing = cli(
        monkeypatch, tmp_path, Fake(routes(go=(503, b"down"))), "--all", "--json"
    )
    assert catalog_missing == budget_module.EXIT_ERROR


def test_cli_without_selector_makes_no_request(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = Fake(routes())
    code = cli(monkeypatch, tmp_path, fake, "--json")
    assert code == 0
    assert fake.calls == []
    assert json.loads(capsys.readouterr().out)["models"] == []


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


def test_scheduler_filter_skips_paid_models_only() -> None:
    models = [
        "opencode-go/deepseek-v4.1-flash",
        "opencode-go/muse-ember-1.1-free",
        "opencode-go/subq-savant-1.4-free",
        "opencode-go/beam-contributor",
        "opencode/gpt-6-luna",
        "groq-free/llama",
    ]
    skipped = budget_module.blocked_paid_models(models, budget=FakeBudget(blocked("weekly")))
    assert skipped == {
        "opencode-go/deepseek-v4.1-flash":
            "Go weekly allowance is rate-limited; free-promo models are unaffected"
    }


@pytest.mark.parametrize("status", ["missing", "expired", "error"])
def test_scheduler_filter_fails_open(status: str) -> None:
    skipped = budget_module.blocked_paid_models(
        ["opencode-go/deepseek-v4.1-flash"], budget=FakeBudget(section(status))
    )
    assert skipped == {}


def test_scheduler_filter_fails_open_on_an_unexpected_error() -> None:
    class Broken:
        def usage(self) -> dict:
            raise RuntimeError("cache exploded")

    assert budget_module.blocked_paid_models(
        ["opencode-go/deepseek-v4.1-flash"], budget=Broken()
    ) == {}


def test_scheduler_filter_is_off_by_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FACTORY_PROVIDER_BUDGET", "off")
    skipped = budget_module.blocked_paid_models(
        ["opencode-go/deepseek-v4.1-flash"], budget=FakeBudget(blocked("weekly"))
    )
    assert skipped == {}


def test_scheduler_filter_handles_unprefixed_opencode_models() -> None:
    assert budget_module.blocked_paid_models(
        ["paid-go", "hy4-flash-free"], source="opencode-free",
        budget=FakeBudget(blocked("rolling")),
    ) == {"paid-go": "Go rolling allowance is rate-limited; free-promo models are unaffected"}
    assert budget_module.blocked_paid_models(
        ["paid-go"], source="kilo-auto", budget=FakeBudget(blocked("rolling"))
    ) == {}


def test_scheduler_filter_does_not_read_meters_without_paid_models(tmp_path: Path) -> None:
    fake = Fake(routes())
    budget = usage_module.Budget(env={"OPENCODE_API_KEY": SECRET}, get=fake,
                                  cache_file=tmp_path / "cache.json", max_age=0)
    assert budget_module.blocked_paid_models(
        ["opencode-go/muse-ember-1.1-free", "groq-free/llama"], budget=budget
    ) == {}
    assert fake.calls == []


def free_catalog() -> dict:
    def model() -> dict:
        return {
            "type": "chat",
            "capabilities": {"tools": {"supported": True}},
            "cost": {"text": {"input": {"price": 0, "cache": {}}, "output": {"price": 0}}},
        }

    return {"opencode-go": {"models": {"free-a": model(), "free-b": model()}}}


def test_select_next_records_budget_skips(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        budget_module, "blocked_paid_models",
        lambda models, source=None: {"free-a": "Go weekly allowance is rate-limited"},
    )
    selected = select_next("opencode-free", "1000000000041", set(), {}, catalog_json=free_catalog())
    assert selected["model"] == "free-b"
    assert selected["skipped_by_budget"] == ["free-a"]
    assert "rate-limited" in selected["budget_note"]


def test_select_next_exhausts_when_budget_skips_every_candidate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        budget_module, "blocked_paid_models",
        lambda models, source=None: {"free-a": "blocked", "free-b": "blocked"},
    )
    with pytest.raises(ExhaustedCandidatesError, match="rate-limited paid allowance"):
        select_next("opencode-free", "1000000000041", set(), {}, catalog_json=free_catalog())


def test_human_table_shows_meters_and_unknowns(tmp_path: Path) -> None:
    budget = usage_module.Budget(
        env={"OPENCODE_API_KEY": SECRET}, get=Fake(routes()), max_age=0,
        cache_file=tmp_path / "cache.json",
    )
    payload = budget_module.report(
        ["opencode-go/deepseek-v4.1-flash", "opencode/gpt-6-luna"],
        want_all=False, budget=budget, plan="go",
    )
    rendered = budget_module.human_table(payload)
    assert "meters ok" in rendered
    assert "rolling" in rendered and "resets" in rendered
    assert "unknown" in rendered  # Zen has no published allowance
    assert "free-promo" in rendered.lower()
