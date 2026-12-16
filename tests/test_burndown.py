"""``baste burndown``: active-lane pace, closure attribution and the forecast."""

from __future__ import annotations

import base64
import json
from datetime import datetime, timedelta
from typing import Any

import pytest
from test_factory_console import (  # type: ignore[import-not-found]
    START,
    FakeGitHub,
    fake,
    invoke,
)

from rotisserie.factory_console.context import UsageError
from rotisserie.factory_console.github import JSON, GitHub, Obj
from rotisserie.factory_console.service import burndown, providers
from rotisserie.factory_console.service.burndown import (
    LanePolicy,
    LaneStat,
    normalize_model,
)

__all__ = ["fake"]

NOW: datetime = START
ONE_DAY = timedelta(days=1)


def policy(
    *,
    active: tuple[str, ...] = ("opencode-free",),
    disabled: tuple[str, ...] = (),
    blocked: tuple[str, ...] = (),
) -> LanePolicy:
    return LanePolicy(frozenset(active), frozenset(disabled), frozenset(blocked))


def labels(*names: str) -> tuple[str, ...]:
    return tuple(names)


def forecast(**overrides: Any) -> burndown.Burndown:
    values: dict[str, Any] = {
        "open_issues": 10,
        "closed_labels": [labels("via:opencode-free/m")] * 20,
        "created": 6,
        "since": NOW - 7 * ONE_DAY,
        "now": NOW,
        "window": "7d",
        "policy": policy(),
    }
    values.update(overrides)
    return burndown.forecast(**values)


def stats_payload(
    models: list[tuple[str, str, Obj]],
    exclusions: dict[str, list[str]] | None = None,
    generated_at: str = "2026-11-21T22:50:00Z",
) -> dict[str, str]:
    entries: list[JSON] = [
        {
            "source": source,
            "model": model,
            "health": health,
            "windows": {"7d": {"runs": 10, "delivered": 5, "failed": 5}},
        }
        for source, model, health in models
    ]
    exclusions_obj: Obj = {source: list(names) for source, names in (exclusions or {}).items()}
    payload: Obj = {
        "generated_at": generated_at,
        "models": entries,
        "model_exclusions": {
            "generated_at": generated_at,
            "sources": exclusions_obj,
        },
    }
    raw = json.dumps(payload).encode()
    return {"content": base64.b64encode(raw).decode()}


def closed_page(rows: int, label: str = "via:opencode-free/m") -> dict[str, object]:
    return {"total_count": rows, "items": [{"labels": [{"name": label}]}] * rows}


def query_routes(
    fake: FakeGitHub,
    *,
    open_issues: int,
    closed: int,
    created: int,
    labels_on_closed: list[list[str]] | None = None,
) -> None:
    fake.routes[r"is%3Aopen"] = {"total_count": open_issues}
    rows = labels_on_closed or []
    if labels_on_closed is None:
        items = [{"labels": [{"name": "via:opencode-free/m"}]}] * closed
    else:
        items = [{"labels": [{"name": name} for name in row]} for row in rows]
    fake.routes[r"is%3Aclosed"] = {"total_count": closed, "items": items}
    fake.routes[r"created%3A%3E"] = {"total_count": created}


def test_burning_projects_net_and_closure_only_times() -> None:
    found = forecast(open_issues=10, closed_labels=[labels("via:opencode-free/m")] * 20)
    assert found.status == "burning"
    assert found.closures_per_day == round(20 / 7, 2)
    assert found.openings_per_day == round(6 / 7, 2)
    assert found.net_burn_per_day == 2.0
    assert found.net_eta_days == 5.0
    assert found.closure_only_eta_days == 3.5
    assert found.net_eta == NOW + timedelta(days=5)
    assert found.closure_only_eta == NOW + timedelta(days=3.5)
    assert found.active_closures == 20 and found.inactive_closures == 0


def test_growing_and_flat_backlogs_never_reach_zero() -> None:
    growing = forecast(closed_labels=[labels("via:opencode-free/m")] * 5, created=10)
    assert growing.status == "growing"
    assert growing.net_burn_per_day < 0
    assert growing.net_eta_days is None and growing.net_eta is None
    assert growing.closure_only_eta_days is not None
    assert any("opened faster" in note for note in growing.notes)
    flat = forecast(closed_labels=[labels("via:opencode-free/m")] * 10, created=10)
    assert flat.status == "flat"
    assert flat.net_eta_days is None
    assert any("as fast" in note for note in flat.notes)


def test_no_active_closures_leaves_both_forecasts_unknown() -> None:
    found = forecast(
        closed_labels=[
            labels("via:meta/m"),
            labels("via:meta/m"),
            labels(),
        ]
    )
    assert found.status == "no_active_closures"
    assert found.active_closures == 0
    assert found.inactive_closures == 2
    assert found.unattributed_closures == 1
    assert found.net_eta_days is None and found.closure_only_eta_days is None
    assert any("No issue closed" in note for note in found.notes)


def test_empty_backlog_is_already_zero() -> None:
    found = forecast(open_issues=0, closed_labels=[])
    assert found.status == "empty"
    assert found.net_eta_days == 0.0 and found.closure_only_eta_days == 0.0
    assert found.net_eta == NOW and found.closure_only_eta == NOW


def test_absurdly_distant_eta_has_no_calendar_date() -> None:
    found = forecast(
        open_issues=100_000,
        closed_labels=[labels("via:opencode-free/m")],
        created=0,
    )
    assert found.status == "burning"
    assert found.net_eta_days is not None and found.net_eta is None
    assert found.closure_only_eta_days is not None and found.closure_only_eta is None
    assert any("1,000 years out" in note for note in found.notes)
    assert any("closure-only projection" in note for note in found.notes)


def test_forecast_requires_a_positive_window() -> None:
    with pytest.raises(ValueError, match="before now"):
        forecast(since=NOW, now=NOW)


def test_lane_attribution_separates_active_inactive_and_unlabelled() -> None:
    found = forecast(
        closed_labels=[
            labels("via:opencode-free/model-free"),
            labels("via:opencode-free/model-free"),
            labels("via:meta/muse-ember-1.1"),
            labels(),
            labels("via:not-a-lane"),
        ],
        policy=policy(
            active=("opencode-free",),
            disabled=("meta",),
            blocked=("muse-ember-1.1",),
        ),
    )
    assert found.active_closures == 2
    assert found.inactive_closures == 1
    assert found.unattributed_closures == 2
    rows = {(row.route, row.model): row for row in found.lanes}
    assert rows[("opencode-free", "model-free")].active is True
    assert rows[("meta", "muse-ember-1.1")].active is False
    assert "turned off" in rows[("meta", "muse-ember-1.1")].reason
    payload = found.to_dict()
    assert payload["active_providers"] == ["opencode-free"]
    assert payload["closed_listing_truncated"] is False
    assert isinstance(payload["lanes"], list)


def test_normalize_model_and_lane_parsing() -> None:
    assert normalize_model("opencode-go/opencode-go/Muse-Ember-1.1-free") == "muse-ember-1.1"
    assert normalize_model("vendor/model:free") == "model"
    assert normalize_model("plain-model-free") == "plain-model"
    assert burndown.lane_of("via:opencode-free/subq-savant-1.4-free") == (
        "opencode-free",
        "subq-savant-1.4-free",
    )
    assert burndown.lane_of("via:noslash") is None
    assert burndown.lane_of("plain") is None


def test_policy_checks_provider_route_and_model_blocks() -> None:
    found = policy(active=("opencode-free",), disabled=("meta",), blocked=("muse-ember-1.1",))
    assert found.check("opencode-free", "subq-savant-1.4-free") == (True, "")
    assert found.check("meta", "muse-ember-1.1") == (False, "provider is turned off")
    assert found.check("z-ai", "glm") == (False, "provider is not set up")
    assert found.check("opencode-free", "muse-ember-1.1-free") == (
        False,
        "model is turned off, excluded, paused or retired",
    )
    assert found.check("local", "subq-savant-1.4-free") == (True, "")
    assert found.check("local", "muse-ember-1.1")[0] is False


def test_read_applies_fleet_exclusions_health_and_disabled_providers(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    variables = {
        "FACTORY_DISABLED_PROVIDERS": "meta,nvidia",
        "FACTORY_DISABLED_MODELS": "opencode-free=opencode-go/muse-ember-1.1-free",
    }
    monkeypatch.setattr(providers, "repository_variables", lambda _github: variables)
    fake.routes["secret-list"] = [
        {"name": "OPENCODE_GO_CLIENT_ID"},
        {"name": "NVIDIA_API_KEY"},
        {"name": "COHERE_API_KEY"},
    ]
    future = (NOW + timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    past = (NOW - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    fake.routes["contents/factory-stats.json"] = stats_payload(
        [
            ("opencode-free", "subq-savant-1.4-free", {"status": "healthy"}),
            ("opencode-free", "muse-ember-1.1-free", {"status": "healthy"}),
            ("opencode-free", "excluded-free:free", {"status": "healthy"}),
            ("meta", "other-model", {"status": "healthy"}),
            ("nvidia", "nemotron", {"status": "healthy"}),
            ("cohere-eval", "paused-model", {"status": "cooling", "cooldown_until": future}),
            ("cohere-eval", "retired-model", {"status": "retired"}),
            ("cohere-eval", "warm-model", {"status": "cooling", "cooldown_until": past}),
        ],
        exclusions={"opencode-free": ["excluded-free:free"]},
    )
    github = GitHub("acme/widgets")
    lanes = [
        ("opencode-free", "subq-savant-1.4-free"),
        ("opencode-free", "muse-ember-1.1-free"),
        ("opencode-free", "excluded-free:free"),
        ("meta", "other-model"),
        ("nvidia", "nemotron"),
        ("cohere-eval", "paused-model"),
        ("cohere-eval", "retired-model"),
        ("cohere-eval", "warm-model"),
    ]
    query_routes(
        fake,
        open_issues=10,
        closed=len(lanes),
        created=0,
        labels_on_closed=[[f"via:{source}/{model}"] for source, model in lanes],
    )
    found = burndown.read(github, now=NOW, since=NOW - 7 * ONE_DAY, window="7d")
    rows = {(row.route, row.model): row for row in found.lanes}
    assert rows[("opencode-free", "subq-savant-1.4-free")].active is True
    assert rows[("cohere-eval", "warm-model")].active is True
    assert rows[("nvidia", "nemotron")].active is False
    assert rows[("meta", "other-model")].active is False
    assert rows[("cohere-eval", "paused-model")].active is False
    assert rows[("cohere-eval", "retired-model")].active is False
    assert rows[("opencode-free", "muse-ember-1.1-free")].active is False
    assert rows[("opencode-free", "excluded-free:free")].active is False
    assert found.policy.disabled_providers == frozenset({"meta", "nvidia"})
    assert rows[("meta", "other-model")].reason == "provider is turned off"
    assert rows[("cohere-eval", "paused-model")].reason.startswith("model is turned off")
    # A stale exclusions block is reported instead of silently trusted.
    fake.routes["contents/factory-stats.json"] = stats_payload(
        [], exclusions={"opencode-free": ["anything"]}, generated_at="2020-01-01T00:00:00Z"
    )
    stale = burndown.read(github, now=NOW, since=NOW - 7 * ONE_DAY, window="7d")
    assert any("exclusions are missing or stale" in note for note in stale.notes)


def test_read_without_a_stats_snapshot_says_so(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(providers, "repository_variables", lambda _github: {})
    fake.routes["secret-list"] = [{"name": "OPENCODE_GO_CLIENT_ID"}]
    github = GitHub("acme/widgets")
    query_routes(fake, open_issues=3, closed=2, created=1)
    found = burndown.read(github, now=NOW, since=NOW - 7 * ONE_DAY, window="7d")
    assert any("No published model reliability snapshot" in note for note in found.notes)
    assert found.active_closures == 2


def test_closed_listing_pages_and_reports_truncation(fake: FakeGitHub) -> None:
    page_one = closed_page(100)
    page_two = closed_page(1)
    fake.routes[r"is%3Aclosed.*&page=1$"] = page_one
    fake.routes[r"is%3Aclosed.*&page=2$"] = page_two
    page_one["total_count"] = 101
    page_two["total_count"] = 101
    github = GitHub("acme/widgets")
    total, rows, truncated = burndown._closed_labels(
        github, repo="acme/widgets", since=NOW - ONE_DAY
    )
    assert total == 101 and len(rows) == 101 and truncated is False
    fake.routes[r"is%3Aclosed.*&page=2$"] = {"total_count": 101, "items": []}
    github = GitHub("acme/widgets")
    total, rows, truncated = burndown._closed_labels(
        github, repo="acme/widgets", since=NOW - ONE_DAY
    )
    assert total == 101 and len(rows) == 100 and truncated is True


def test_cli_json_and_human_output_count_only_active_lanes(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(providers, "repository_variables", lambda _github: {})
    fake.routes["secret-list"] = [{"name": "OPENCODE_GO_CLIENT_ID"}]
    fake.routes["contents/factory-stats.json"] = stats_payload([])
    query_routes(
        fake,
        open_issues=10,
        closed=6,
        created=5,
        labels_on_closed=[
            ["via:opencode-free/subq-savant-1.4-free"],
            ["via:opencode-free/subq-savant-1.4-free"],
            ["via:opencode-free/subq-savant-1.4-free"],
            ["via:opencode-free/subq-savant-1.4-free"],
            ["via:meta/muse-ember-1.1"],
            [],
        ],
    )
    code, out = invoke(["burndown", "--json", "--since", "7d"])
    assert code == 0
    data = json.loads(out)
    assert data["open_issues"] == 10
    assert data["closed_in_window"] == 6
    assert data["active_closures_in_window"] == 4
    assert data["inactive_closures_in_window"] == 1
    assert data["unattributed_closures_in_window"] == 1
    assert data["status"] == "growing"
    assert data["net_eta"] is None
    assert data["closure_only_eta_days"] == 17.5
    assert data["active_providers"] == ["opencode-free"]

    code, text = invoke(["burndown", "--since", "7d"])
    assert code == 0
    assert "Issue burn-down at the last 7d pace (active lanes only)" in text
    assert "Left out of pace, inactive lanes: meta/muse-ember-1.1 (1)" in text
    assert "never at this pace" in text
    assert "Without new intake" in text


def test_cli_rejects_a_since_that_is_not_before_now(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(providers, "repository_variables", lambda _github: {})
    code, out = invoke(["burndown", "--json", "--since", "0h"])
    assert code == 2
    assert "must start before now" in json.loads(out)["error"]
    with pytest.raises(UsageError, match="takes 24h"):
        from rotisserie.factory_console.commands import burndown as command

        command._since("yesterday", NOW)


def test_render_shows_active_lane_table_and_inactive_summary() -> None:
    from rotisserie.factory_console.commands import burndown as command

    rows = tuple(
        LaneStat("opencode-free", f"model-{index}", index + 1, True, "") for index in range(6)
    ) + tuple(
        LaneStat("meta", f"old-{index}", 1, False, "provider is turned off") for index in range(8)
    )
    found = burndown.Burndown(
        window="7d",
        window_hours=168.0,
        since=NOW - 7 * ONE_DAY,
        now=NOW,
        open_issues=10,
        closed=14,
        created=3,
        active_closures=6,
        inactive_closures=8,
        unattributed_closures=0,
        closures_per_day=0.86,
        openings_per_day=0.43,
        net_burn_per_day=0.43,
        net_change=3,
        status="burning",
        net_eta_days=23.33,
        net_eta=NOW + timedelta(days=23.33),
        closure_only_eta_days=11.67,
        closure_only_eta=NOW + timedelta(days=11.67),
        lanes=rows,
        policy=policy(),
        truncated=False,
        notes=(),
    )
    text = _capture_render(command, found)
    assert "Active lanes (closures in window)" in text
    assert "model-0" in text and "old-0" in text
    assert "and 2 more" in text


def _capture_render(command: Any, found: burndown.Burndown) -> str:
    import io

    from rotisserie.factory_console.ui import Console

    out = io.StringIO()
    command.render(Console(out), found)
    return out.getvalue()
