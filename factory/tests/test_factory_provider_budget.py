"""Provider budget report, CLI exit codes and dispatch-candidate wiring."""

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
from tests.provider_budget_fakes import (  # noqa: E402
    GO_CATALOG,
    PAID_ALLOWANCE,
    SECRET,
    ZEN_CATALOG,
    Fake,
    FakeBudget,
    blocked,
    chat_row,
    lane_catalog,
    routes,
    section,
    usage_body,
)


def test_model_record_joins_published_allowance_per_plan() -> None:
    row = GO_CATALOG["data"][0]
    wide = budget_module.model_record(
        "opencode-go/deepseek-v4.1-flash", meters=section("ok"), row=row, plan="go-plus"
    )
    assert wide["class"] == "paid-go"
    assert wide["monthly_limit_usd"] == 200
    assert wide["monthly_limit_by_plan"] == {"go": 100, "go-plus": 200, "go-teams": 105}
    assert wide["consumption"] == "unknown"
    assert wide["usable"] == "usable"
    assert wide["applicable_meters"] == list(usage_module.METERS)
    narrow = budget_module.model_record(
        "opencode-go/deepseek-v4.1-flash", meters=section("ok"), row=row, plan="go"
    )
    assert narrow["monthly_limit_usd"] == 100


def test_contributor_model_reports_its_published_allowance() -> None:
    """A contributor name is not free: the row publishes a paid allowance."""
    record = budget_module.model_record(
        "opencode-go/muse-spark-1.3-contributor",
        meters=section("ok"),
        row=GO_CATALOG["data"][3],
        plan="go",
    )
    assert record["class"] == "paid-go"
    assert record["free_promo"] is False
    assert record["monthly_limit_usd"] == 60
    assert record["monthly_limit_by_plan"] == {"go": 60, "go-plus": 120, "go-teams": 65}
    assert record["usable"] == "usable"


def test_model_without_price_metadata_is_unknown_and_never_paid() -> None:
    record = budget_module.model_record(
        "opencode-go/price-missing",
        meters=blocked("weekly"),
        row=GO_CATALOG["data"][4],
        plan="go",
    )
    assert record["class"] == "unknown"
    assert record["usable"] == "unknown"
    assert record["applicable_meters"] == []
    assert "never treated as paid" in record["reason"]
    absent = budget_module.model_record(
        "opencode-go/not-in-catalog", meters=blocked("weekly"), row=None, plan="go"
    )
    assert absent["class"] == "unknown"
    assert absent["catalog_listed"] is False
    assert absent["usable"] == "unknown"


def test_zen_model_reports_unknown_rather_than_zero() -> None:
    record = budget_module.model_record(
        "opencode/gpt-6-luna",
        meters=blocked("rolling"),
        row=ZEN_CATALOG["data"][1],
        plan="go",
    )
    assert record["class"] == "zen"
    assert record["usable"] == "unknown"
    assert record["monthly_limit_usd"] is None
    assert record["consumption"] == "unknown"
    assert record["applicable_meters"] == []
    assert "not published" in record["reason"]
    zero_price_zen = budget_module.model_record(
        "opencode/big-pickle", meters=blocked("weekly"), row=ZEN_CATALOG["data"][0], plan="go"
    )
    assert zero_price_zen["class"] == "zen"
    assert zero_price_zen["free_promo"] is False
    assert zero_price_zen["usable"] == "unknown"


def test_free_promo_model_stays_usable_while_meters_are_rate_limited() -> None:
    record = budget_module.model_record(
        "opencode-go/muse-ember-1.1-free",
        meters=blocked("weekly"),
        row=GO_CATALOG["data"][1],
        plan="go",
    )
    assert record["class"] == "free"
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
    assert len(payload["notes"]) == 4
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


CLASSES = {
    "opencode-go/deepseek-v4.1-flash": "paid-go",
    "opencode-go/muse-spark-1.3-contributor": "paid-go",
    "opencode-go/muse-ember-1.1-free": "free",
    "opencode-go/subq-savant-1.4-free": "free",
    "opencode-go/price-missing": "unknown",
    "opencode/gpt-6-luna": "zen",
    "groq-free/llama": "other",
}


def test_scheduler_filter_skips_only_models_classified_paid_go() -> None:
    models = list(CLASSES)
    skipped = budget_module.blocked_paid_models(
        models, classification=CLASSES, budget=FakeBudget(blocked("weekly"))
    )
    assert set(skipped) == {
        "opencode-go/deepseek-v4.1-flash",
        "opencode-go/muse-spark-1.3-contributor",
    }
    assert skipped["opencode-go/deepseek-v4.1-flash"] == (
        "Go weekly allowance is rate-limited; free, Zen and unclassified models "
        "are unaffected"
    )


def test_scheduler_filter_skips_nothing_without_catalog_classification() -> None:
    """A marker-less zero-price model is not guessed into the paid class."""
    assert budget_module.blocked_paid_models(
        ["big-pickle", "free-a", "opencode-go/deepseek-v4.1-flash"],
        budget=FakeBudget(blocked("weekly")),
    ) == {}


def test_scheduler_filter_never_skips_free_zen_or_unknown_models() -> None:
    only_unpaid = {
        "big-pickle": "zen",
        "free-a": "free",
        "price-missing": "unknown",
        "groq/x": "other",
    }
    assert budget_module.blocked_paid_models(
        list(only_unpaid), classification=only_unpaid, budget=FakeBudget(blocked("weekly"))
    ) == {}


@pytest.mark.parametrize("status", ["missing", "expired", "error"])
def test_scheduler_filter_fails_open(status: str) -> None:
    skipped = budget_module.blocked_paid_models(
        ["opencode-go/deepseek-v4.1-flash"],
        classification=CLASSES,
        budget=FakeBudget(section(status)),
    )
    assert skipped == {}


def test_scheduler_filter_fails_open_on_an_unexpected_error() -> None:
    class Broken:
        def usage(self) -> dict:
            raise RuntimeError("cache exploded")

    assert budget_module.blocked_paid_models(
        ["opencode-go/deepseek-v4.1-flash"], classification=CLASSES, budget=Broken()
    ) == {}


def test_scheduler_filter_is_off_by_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FACTORY_PROVIDER_BUDGET", "off")
    skipped = budget_module.blocked_paid_models(
        ["opencode-go/deepseek-v4.1-flash"],
        classification=CLASSES,
        budget=FakeBudget(blocked("weekly")),
    )
    assert skipped == {}


def test_scheduler_filter_reports_the_earliest_limited_meter() -> None:
    skipped = budget_module.blocked_paid_models(
        ["opencode-go/deepseek-v4.1-flash"],
        classification=CLASSES,
        budget=FakeBudget(blocked("monthly", "weekly", "rolling")),
    )
    assert "Go rolling allowance" in skipped["opencode-go/deepseek-v4.1-flash"]


def test_scheduler_filter_does_not_read_meters_without_paid_models(tmp_path: Path) -> None:
    fake = Fake(routes())
    budget = usage_module.Budget(env={"OPENCODE_API_KEY": SECRET}, get=fake,
                                  cache_file=tmp_path / "cache.json", max_age=0)
    assert budget_module.blocked_paid_models(
        ["opencode-go/muse-ember-1.1-free", "groq-free/llama"],
        classification={"opencode-go/muse-ember-1.1-free": "free"},
        budget=budget,
    ) == {}
    assert fake.calls == []


def test_select_next_keeps_a_markerless_zero_price_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Live repro: big-pickle is Zen at zero price with no name marker."""
    monkeypatch.setattr(
        budget_module, "Budget", lambda **kwargs: FakeBudget(blocked("weekly"))
    )
    catalog = {"opencode": {"models": {"big-pickle": chat_row()}}}
    selected = select_next("opencode-free", "1000000000041", set(), {}, catalog_json=catalog)
    assert selected["model"] == "big-pickle"
    assert "skipped_by_budget" not in selected
    assert "budget_note" not in selected


def test_select_next_skips_a_classified_paid_go_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        budget_module, "Budget", lambda **kwargs: FakeBudget(blocked("weekly"))
    )
    catalog = {
        "opencode-go": {
            "models": {
                "free-a": chat_row(),
                "deepseek-v4.1-flash": chat_row(price=0.15, allowance=PAID_ALLOWANCE),
            }
        }
    }
    monkeypatch.setattr(
        "factory_opencode_go.free_models",
        lambda payload: ["free-a", "deepseek-v4.1-flash"],
    )
    selected = select_next("opencode-free", "1000000000041", set(), {}, catalog_json=catalog)
    assert selected["model"] == "free-a"
    assert selected["skipped_by_budget"] == ["deepseek-v4.1-flash"]


def test_select_next_exhausts_when_budget_skips_every_candidate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        budget_module, "blocked_paid_models",
        lambda models, classification=None, budget=None: dict.fromkeys(models, "blocked"),
    )
    with pytest.raises(ExhaustedCandidatesError, match="rate-limited paid allowance"):
        select_next("opencode-free", "1000000000041", set(), {}, catalog_json=lane_catalog())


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
