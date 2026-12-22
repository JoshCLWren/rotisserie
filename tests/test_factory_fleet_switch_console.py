"""``providers`` and ``models`` turn providers and models off or on for the fleet."""

from __future__ import annotations

import base64
import io
import json
from collections.abc import Sequence
from datetime import UTC, datetime

import pytest

from rotisserie import cli, web
from rotisserie.factory_console import commands
from rotisserie.factory_console.github import GitHub, GitHubError
from rotisserie.factory_console.service import catalog, fleet, model_choice
from rotisserie.factory_console.tracker import Clock

REPO = "acme/widgets"
NOW = datetime(2026, 11, 23, 22, 0, tzinfo=UTC)


class Variables(GitHub):
    """Repository variables and secrets in memory; every other read is empty."""

    def __init__(self, values: dict[str, str] | None = None, stats: object = None) -> None:
        super().__init__(REPO)
        self.values = dict(values or {})
        self.stats = stats
        self.writes: list[list[str]] = []

    def _run(
        self, args: Sequence[str], *, stdin: str | None = None, allow_exit_one: bool = False
    ) -> str:
        argv = list(args)
        if argv[:2] == ["variable", "list"]:
            return json.dumps([{"name": k, "value": v} for k, v in self.values.items()])
        if argv[:2] == ["variable", "set"]:
            self.writes.append(argv)
            self.values[argv[2]] = argv[argv.index("--body") + 1]
            return ""
        if argv[:2] == ["variable", "delete"]:
            self.writes.append(argv)
            self.values.pop(argv[2], None)
            return ""
        if argv[:2] == ["secret", "list"]:
            return json.dumps([{"name": "OPENCODE_GO_CLIENT_ID"}, {"name": "NVIDIA_API_KEY"}])
        if argv[0] == "api" and any("factory-stats.json" in item for item in argv):
            value = self.stats or {}
            raw = "Accept: application/vnd.github.raw" in " ".join(argv)
            if raw and isinstance(value, dict) and set(value) == {"content"}:
                return base64.b64decode(str(value["content"])).decode()
            return json.dumps(value)
        return "[]" if argv[0] != "api" else "{}"


def run(github: Variables, argv: list[str], monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    monkeypatch.setattr(catalog, "opencode_catalog", lambda: [])
    monkeypatch.setattr(catalog, "live_models", lambda provider: None)
    arguments = cli.parser().parse_args(["factory", "--repo", REPO, "--json", *argv])
    out = io.StringIO()
    code = commands.main(
        arguments,
        env={"TERM": "xterm"},
        stdout=out,
        stdin=io.StringIO(),
        clock=Clock(now=lambda: NOW, sleep=lambda _: None),
        executable="sh",
    )
    data: dict[str, object] = json.loads(out.getvalue().strip().splitlines()[-1])
    data["exit_code"] = code
    return data


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch) -> Variables:
    found = Variables()
    monkeypatch.setattr(GitHub, "_run", lambda self, args, **kw: Variables._run(found, args))
    return found


def test_disable_local_ollama_writes_the_delivered_list_and_a_private_reason(
    github: Variables, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = run(github, ["providers", "disable", "local-ollama", "--reason", "fans"], monkeypatch)
    assert data["exit_code"] == 0
    assert github.values["FACTORY_DISABLED_PROVIDERS"] == "local-ollama"
    notes = json.loads(github.values["FACTORY_DISABLED_REASONS"])
    assert notes["provider:local-ollama"]["reason"] == "fans"
    listing = run(github, ["providers"], monkeypatch)
    rows = {row["provider"]: row for row in listing["providers"]}  # type: ignore[attr-defined]
    assert rows["local-ollama"]["disabled"] is True
    assert rows["local-ollama"]["disabled_reason"] == "fans"
    assert rows["opencode-go"]["disabled"] is False
    run(github, ["providers", "enable", "local-ollama"], monkeypatch)
    assert "FACTORY_DISABLED_PROVIDERS" not in github.values
    assert "FACTORY_DISABLED_REASONS" not in github.values


def test_provider_alias_is_stored_as_the_factory_source(
    github: Variables, monkeypatch: pytest.MonkeyPatch
) -> None:
    run(github, ["providers", "disable", "opencode-go"], monkeypatch)
    assert github.values["FACTORY_DISABLED_PROVIDERS"] == "opencode-free"
    data = run(github, ["providers", "disable", "opencode-go"], monkeypatch)
    assert data["changed"] is False


def test_unknown_provider_and_bad_usage_are_refused(
    github: Variables, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert run(github, ["providers", "disable", "nope"], monkeypatch)["exit_code"] == 2
    assert run(github, ["providers", "disable"], monkeypatch)["exit_code"] == 2
    assert run(github, ["models", "disable", "opencode-go"], monkeypatch)["exit_code"] == 2
    assert not github.writes


def test_model_disable_adds_the_provider_prefix_shown_by_models(
    github: Variables, monkeypatch: pytest.MonkeyPatch
) -> None:
    run(
        github,
        ["models", "disable", "opencode-go", "hy4-flash-free", "--reason=flaky"],
        monkeypatch,
    )
    assert github.values["FACTORY_DISABLED_MODELS"] == "opencode-free=opencode-go/hy4-flash-free"
    listing = run(github, ["models", "opencode-go"], monkeypatch)
    rows = {row["model"]: row for row in listing["models"]}  # type: ignore[attr-defined]
    assert rows["opencode-go/hy4-flash-free"]["disabled"] is True
    assert rows["opencode-go/hy4-flash-free"]["disabled_reason"] == "flaky"
    run(github, ["models", "enable", "opencode-go", "opencode-go/hy4-flash-free"], monkeypatch)
    assert "FACTORY_DISABLED_MODELS" not in github.values


def stats(*rows: tuple[str, str, int, int]) -> dict[str, str]:
    entries = [
        {
            "source": source,
            "model": model,
            "health": {"status": "healthy"},
            "windows": {"7d": {"runs": runs, "delivered": delivered, "failed": runs - delivered}},
        }
        for source, model, runs, delivered in rows
    ]
    payload = {
        "generated_at": "2026-11-23T21:00:00Z",
        "models": entries,
        "providers": [],
        "model_exclusions": {"generated_at": "2026-11-23T21:50:00Z", "sources": {}},
    }
    return {"content": base64.b64encode(json.dumps(payload).encode()).decode()}


def stats_with_availability(model: str, until: str) -> dict[str, str]:
    published = json.loads(base64.b64decode(stats(("opencode-free", model, 4, 3))["content"]))
    published["model_availability"] = {
        "generated_at": "2026-11-23T21:55:00Z",
        "sources": {
            "opencode-free": {
                model: {
                    "status": "cooling",
                    "available_after": until,
                    "basis": "retry-after",
                }
            }
        },
    }
    return {"content": base64.b64encode(json.dumps(published).encode()).decode()}


def test_models_list_shows_the_stored_availability_boundary(
    github: Variables, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = "opencode-go/subq-savant-1.4-free"
    github.stats = stats_with_availability(model, "2026-11-24T10:11:53+00:00")
    listing = run(github, ["models", "opencode-go"], monkeypatch)
    rows = {row["model"]: row for row in listing["models"]}  # type: ignore[attr-defined]
    assert rows[model]["availability_status"] == "cooling"
    assert rows[model]["available_after"] == "2026-11-24T10:11:53+00:00"
    assert rows[model]["availability_basis"] == "retry-after"


def test_unstick_never_picks_a_disabled_provider_or_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(catalog, "live_models", lambda provider: None)
    snapshot = stats(
        ("opencode-free", "hy4-flash-free", 10, 9),
        ("opencode-free", "nemotron-free", 10, 5),
        ("nvidia", "llama-org/llama-9", 10, 8),
    )
    values = {
        "FACTORY_DISABLED_PROVIDERS": "nvidia",
        "FACTORY_DISABLED_MODELS": "opencode-free=opencode-go/hy4-flash-free",
    }
    github = Variables(values, snapshot)
    _, ranked, *_ = model_choice.choose_models(github, values, NOW, None, None)
    assert [model for _, model, _ in ranked] == ["opencode-go/nemotron-free"]
    _, named, *_ = model_choice.choose_models(github, values, NOW, "nvidia", None)
    assert [model for _, model, _ in named] == ["nvidia/llama-org/llama-9"]
    _, unswitched, *_ = model_choice.choose_models(github, {}, NOW, None, None)
    assert len(unswitched) == 3


def test_fleet_state_reads_only_well_formed_entries() -> None:
    state = fleet.state(
        {"FACTORY_DISABLED_PROVIDERS": 'kilo-auto,Bad"', "FACTORY_DISABLED_REASONS": "not json"}
    )
    assert list(state.providers) == ["kilo-auto"]
    assert state.provider_off("kilo-auto") is not None


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (
            {"operation": "provider_switch", "provider": "local-ollama", "reason": "loud fans"},
            ["providers", "disable", "local-ollama", "--reason=loud fans"],
        ),
        (
            {"operation": "provider_switch", "provider": "local-ollama", "enabled": True},
            ["providers", "enable", "local-ollama", "--reason="],
        ),
        (
            {
                "operation": "model_switch",
                "provider": "opencode-go",
                "model": "opencode-go/hy4-flash-free",
                "reason": "out of credits, #234",
            },
            [
                "models",
                "disable",
                "opencode-go",
                "opencode-go/hy4-flash-free",
                "--reason=out of credits, #234",
            ],
        ),
        (
            {
                "operation": "model_switch",
                "provider": "opencode-go",
                "model": "opencode-go/hy4-flash-free",
                "enabled": True,
            },
            ["models", "enable", "opencode-go", "opencode-go/hy4-flash-free", "--reason="],
        ),
    ],
)
def test_web_switch_writes_map_to_cli_commands(
    body: dict[str, object], expected: list[str]
) -> None:
    args = web.write_command(body)
    assert args == expected
    cli.parser().parse_args(["factory", *args])


@pytest.mark.parametrize(
    "body",
    [
        {"operation": "provider_switch", "provider": "--repo=x"},
        {"operation": "provider_switch", "provider": "kilo-auto", "reason": "a\nb"},
        {"operation": "provider_switch", "provider": "kilo-auto", "enabled": "yes"},
        {"operation": "model_switch", "provider": "opencode-go"},
        {"operation": "provider_switch", "provider": "kilo-auto"},
        {"operation": "provider_switch", "provider": "kilo-auto", "reason": "   "},
        {"operation": "model_switch", "provider": "opencode-go", "model": "opencode-go/x"},
    ],
)
def test_web_switch_refuses_unsafe_input(body: dict[str, object]) -> None:
    with pytest.raises(web.InvalidRequest):
        web.write_command(body)


def test_a_failed_variable_read_changes_nothing(
    github: Variables, monkeypatch: pytest.MonkeyPatch
) -> None:
    github.values["FACTORY_DISABLED_PROVIDERS"] = "local-ollama"
    original = Variables._run

    def failing(self: Variables, args: Sequence[str], **_: object) -> str:
        if list(args[:2]) == ["variable", "list"]:
            raise GitHubError("HTTP 502")
        return original(self, args)

    monkeypatch.setattr(GitHub, "_run", lambda self, args, **kw: failing(github, args))
    data = run(github, ["providers", "disable", "kilo-auto"], monkeypatch)
    assert data["exit_code"] == 5
    assert not github.writes
    assert github.values["FACTORY_DISABLED_PROVIDERS"] == "local-ollama"


def provider_stats(*rows: tuple[str, int, int, int, int]) -> dict[str, str]:
    """Published snapshot with per-provider 24h and 7d run/delivery counts."""
    entries = [
        {
            "source": source,
            "windows": {
                "24h": {"runs": day, "delivered": day_delivered},
                "7d": {"runs": week, "delivered": week_delivered},
            },
        }
        for source, day, day_delivered, week, week_delivered in rows
    ]
    payload = {
        "generated_at": "2026-11-23T21:00:00Z",
        "models": [],
        "providers": entries,
        "model_exclusions": {"generated_at": "2026-11-23T21:50:00Z", "sources": {}},
    }
    return {"content": base64.b64encode(json.dumps(payload).encode()).decode()}


def test_providers_audit_lists_only_no_delivery_providers(
    github: Variables, monkeypatch: pytest.MonkeyPatch
) -> None:
    github.values["FACTORY_DISABLED_PROVIDERS"] = "nvidia"
    github.stats = provider_stats(
        ("vercel-ai-gateway", 52, 0, 245, 0),
        ("routeway-free", 37, 0, 240, 0),
        ("nvidia", 5, 0, 20, 0),
        ("opencode-free", 10, 5, 97, 33),
        ("requesty-free", 58, 0, 395, 1),
    )
    data = run(github, ["providers", "audit"], monkeypatch)
    assert data["exit_code"] == 0
    assert [row["provider"] for row in data["providers"]] == [  # type: ignore[attr-defined]
        "vercel-ai-gateway",
        "routeway-free",
    ]
    assert data["wasted_runs"] == 485
    assert data["already_disabled"] == 1
    assert data["applied"] == []
    assert not github.writes


def test_providers_audit_apply_turns_every_candidate_off_with_the_reason(
    github: Variables, monkeypatch: pytest.MonkeyPatch
) -> None:
    github.stats = provider_stats(
        ("vercel-ai-gateway", 52, 0, 245, 0),
        ("routeway-free", 37, 0, 240, 0),
    )
    data = run(
        github,
        ["providers", "audit", "--apply", "--reason", "no deliveries in 7d"],
        monkeypatch,
    )
    assert data["exit_code"] == 0
    assert data["applied"] == ["vercel-ai-gateway", "routeway-free"]
    disabled = github.values["FACTORY_DISABLED_PROVIDERS"].split(",")
    assert "vercel-ai-gateway" in disabled and "routeway-free" in disabled
    notes = json.loads(github.values["FACTORY_DISABLED_REASONS"])
    assert notes["provider:routeway-free"]["reason"] == "no deliveries in 7d"


def test_providers_audit_window_and_min_runs_bound_the_report(
    github: Variables, monkeypatch: pytest.MonkeyPatch
) -> None:
    github.stats = provider_stats(
        ("vercel-ai-gateway", 52, 0, 245, 0),
        ("routeway-free", 37, 0, 240, 0),
    )
    daily = run(github, ["providers", "audit", "--window", "24h"], monkeypatch)
    assert [row["provider"] for row in daily["providers"]] == [  # type: ignore[attr-defined]
        "vercel-ai-gateway",
        "routeway-free",
    ]
    strict = run(github, ["providers", "audit", "--min-runs", "244"], monkeypatch)
    assert [row["provider"] for row in strict["providers"]] == [  # type: ignore[attr-defined]
        "vercel-ai-gateway"
    ]
    refused = run(github, ["providers", "audit", "--min-runs", "0"], monkeypatch)
    assert refused["exit_code"] == 2
    assert not github.writes


def test_providers_audit_says_so_when_every_provider_delivers(
    github: Variables, monkeypatch: pytest.MonkeyPatch
) -> None:
    github.stats = provider_stats(("opencode-free", 10, 5, 97, 33))
    data = run(github, ["providers", "audit"], monkeypatch)
    assert data["exit_code"] == 0
    assert data["providers"] == []
    assert data["wasted_runs"] == 0


def test_models_boost_writes_an_expiring_offer_and_lists_it(
    github: Variables, monkeypatch: pytest.MonkeyPatch
) -> None:
    github.stats = stats(("opencode-free", "opencode-go/subq-savant-1.4-free", 20, 9))
    data = run(
        github,
        [
            "models",
            "boost",
            "opencode-go",
            "opencode-go/subq-savant-1.4-free",
            "--until",
            "72h",
            "--reason",
            "free promo",
        ],
        monkeypatch,
    )
    assert data["exit_code"] == 0
    stored = json.loads(github.values["FACTORY_BOOSTED_MODELS"])
    assert stored == [
        {
            "source": "opencode-free",
            "model": "opencode-go/subq-savant-1.4-free",
            "until": int(NOW.timestamp()) + 3 * 86400,
            "reason": "free promo",
        }
    ]
    listing = run(github, ["models", "opencode-go"], monkeypatch)
    rows = {row["model"]: row for row in listing["models"]}  # type: ignore[attr-defined]
    assert rows["opencode-go/subq-savant-1.4-free"]["boosted_until"] == stored[0]["until"]
    removed = run(
        github,
        ["models", "unboost", "opencode-go", "opencode-go/subq-savant-1.4-free"],
        monkeypatch,
    )
    assert removed["exit_code"] == 0
    assert "FACTORY_BOOSTED_MODELS" not in github.values


def test_models_boost_accepts_the_zen_route(
    github: Variables, monkeypatch: pytest.MonkeyPatch
) -> None:
    github.stats = stats(("opencode-free", "opencode/subq-savant-1.4-free", 20, 9))
    data = run(
        github,
        [
            "models",
            "boost",
            "opencode-go",
            "opencode/subq-savant-1.4-free",
            "--until",
            "72h",
            "--reason",
            "zen promo",
        ],
        monkeypatch,
    )
    assert data["exit_code"] == 0
    stored = json.loads(github.values["FACTORY_BOOSTED_MODELS"])
    assert stored == [
        {
            "source": "opencode-free",
            "model": "opencode/subq-savant-1.4-free",
            "until": int(NOW.timestamp()) + 3 * 86400,
            "reason": "zen promo",
        }
    ]
    listing = run(github, ["models", "opencode-go"], monkeypatch)
    rows = {row["model"]: row for row in listing["models"]}  # type: ignore[attr-defined]
    assert rows["opencode/subq-savant-1.4-free"]["boosted_until"] == stored[0]["until"]
    removed = run(
        github,
        ["models", "unboost", "opencode-go", "opencode/subq-savant-1.4-free"],
        monkeypatch,
    )
    assert removed["exit_code"] == 0
    assert "FACTORY_BOOSTED_MODELS" not in github.values


def test_models_boost_refuses_bad_usage(github: Variables, monkeypatch: pytest.MonkeyPatch) -> None:
    assert run(github, ["models", "boost", "opencode-go"], monkeypatch)["exit_code"] == 2
    assert run(github, ["models", "unboost", "nope", "x"], monkeypatch)["exit_code"] == 2
    assert not github.writes


@pytest.mark.parametrize(
    ("expiry", "message"),
    [
        ([], "Not redlining"),
        (["--until", "0m"], "Not redlining"),
        (["--until", "72h"], "this exact free route"),
    ],
)
def test_saved_boost_explains_the_redline_boundary(
    github: Variables, expiry: list[str], message: str
) -> None:
    args = cli.parser().parse_args(
        ["factory", "--repo", REPO, "models", "boost", "opencode-go", "promo", *expiry]
    )
    out = io.StringIO()
    code = commands.main(
        args,
        env={"TERM": "dumb"},
        stdout=out,
        stdin=io.StringIO(),
        clock=Clock(now=lambda: NOW, sleep=lambda _: None),
        executable="sh",
    )
    assert code == 0
    assert "Saved boost" in out.getvalue() and message in out.getvalue()
    assert "one worker per model" not in out.getvalue()
