"""GitHub API quota and truthful retry information in the factory CLI."""

from __future__ import annotations

import argparse
import io
import json
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

import pytest

from rotisserie.factory_console import commands
from rotisserie.factory_console.conditional import COUNTERS_FILE
from rotisserie.factory_console.github import (
    GitHub,
    GitHubError,
    GitHubRateLimitError,
    _classify,
)
from rotisserie.factory_console.service import limits as api_limits
from rotisserie.factory_console.service import loops as loops_service
from rotisserie.factory_console.tracker import Clock

NOW = datetime(2026, 11, 23, 13, 40, tzinfo=UTC)
RESET = int(NOW.timestamp()) + 1500
QUOTA = {
    "resources": {
        "core": {"limit": 5000, "remaining": 0, "used": 5000, "reset": RESET},
        "graphql": {"limit": 5000, "remaining": 4800, "used": 200, "reset": RESET},
        "search": {"limit": 30, "remaining": 25, "used": 5, "reset": RESET},
    }
}


def invoke(
    monkeypatch: pytest.MonkeyPatch,
    command: Sequence[str],
    *,
    blocked: GitHubRateLimitError | None = None,
    quota: object = QUOTA,
) -> tuple[int, str, list[str]]:
    """Use real argument parsing and the CLI with a scripted, network-free gh adapter."""
    calls: list[str] = []

    def github_run(
        self: GitHub,
        args: Sequence[str],
        *,
        stdin: str | None = None,
        allow_exit_one: bool = False,
    ) -> str:
        assert args[0] == "api"
        path = args[1]
        calls.append(path)
        if path == "rate_limit":
            if isinstance(quota, Exception):
                raise quota
            return json.dumps(quota)
        if blocked is not None:
            raise blocked
        return json.dumps({})

    monkeypatch.setattr(GitHub, "_run", github_run)
    parser = argparse.ArgumentParser()
    subs = parser.add_subparsers(dest="command")
    commands.add_parser(subs)
    arguments = parser.parse_args(["factory", *command])
    stdout = io.StringIO()
    code = commands.main(
        arguments,
        env={"FACTORY_REPO": "acme/widgets"},
        stdout=stdout,
        clock=Clock(now=lambda: NOW),
    )
    return code, stdout.getvalue(), calls


def test_limits_command_shows_real_quota_buckets_and_reset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    code, out, calls = invoke(monkeypatch, ["limits"])
    assert code == 0
    assert calls == ["rate_limit"]
    assert "core: 0 / 5,000 remaining (5,000 used)" in out
    assert "100.0% of limit" in out
    assert "graphql: 4,800 / 5,000 remaining" in out
    assert "4.0% of limit" in out
    assert "search: 25 / 30 remaining" in out
    assert "16.7% of limit" in out
    assert "in 25m 00s" in out


def test_limits_json_includes_resource_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    code, out, _ = invoke(monkeypatch, ["limits", "--json"])
    assert code == 0
    result = json.loads(out)
    assert result["rate_limits"]["core"]["remaining"] == 0
    assert result["rate_limits"]["core"]["reset_at"].startswith("2026-11-23T")
    assert result["rate_limits"]["graphql"]["used"] == 200
    assert result["rate_limits"]["core"]["used_percent"] == 100.0
    assert result["rate_limits"]["core"]["reset_in_seconds"] == 1500
    assert result["rate_limits"]["graphql"]["used_percent"] == 4.0
    assert result["rate_limits"]["search"]["used_percent"] == 16.7


def test_limits_reset_in_the_past_reports_zero_seconds_not_a_negative(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    quota = {
        "resources": {
            "core": {
                "limit": 5000,
                "remaining": 4900,
                "used": 100,
                "reset": int(NOW.timestamp()) - 60,
            }
        }
    }
    code, out, _ = invoke(monkeypatch, ["limits", "--json"], quota=quota)
    assert code == 0
    result = json.loads(out)
    assert result["rate_limits"]["core"]["used_percent"] == 2.0
    assert result["rate_limits"]["core"]["reset_in_seconds"] == 0
    code, out, _ = invoke(monkeypatch, ["limits"], quota=quota)
    assert code == 0
    assert "2.0% of limit" in out
    assert "in 0s" in out


def test_limits_zero_limit_renders_no_share_instead_of_guessing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    quota = {"resources": {"core": {"limit": 0, "remaining": 0, "used": 0, "reset": RESET}}}
    code, out, _ = invoke(monkeypatch, ["limits", "--json"], quota=quota)
    assert code == 0
    result = json.loads(out)
    assert result["rate_limits"]["core"]["used_percent"] is None
    assert result["rate_limits"]["core"]["reset_in_seconds"] == 1500
    code, out, _ = invoke(monkeypatch, ["limits"], quota=quota)
    assert code == 0
    assert "core: 0 / 0 remaining (0 used); resets" in out
    assert "of limit" not in out


def test_used_above_limit_clamps_to_100_percent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Internally inconsistent payload (used > limit): the share clamps to
    # 100.0 in both text and JSON instead of exceeding the window.
    quota = {"resources": {"core": {"limit": 5000, "remaining": 0, "used": 6000, "reset": RESET}}}
    code, out, _ = invoke(monkeypatch, ["limits", "--json"], quota=quota)
    assert code == 0
    assert json.loads(out)["rate_limits"]["core"]["used_percent"] == 100.0
    code, out, _ = invoke(monkeypatch, ["limits"], quota=quota)
    assert code == 0
    assert "100.0% of limit" in out
    assert "120.0% of limit" not in out


def test_used_percent_clamp_is_total_over_bucket_values() -> None:
    # read() drops buckets with any negative field upstream, so a negative
    # used never arrives via the endpoint; the service clamp still keeps
    # direct values inside [0, 100] and null only for an unusable limit.
    over = api_limits.Bucket(limit=5000, remaining=0, used=6000, reset=RESET)
    under = api_limits.Bucket(limit=5000, remaining=5005, used=-5, reset=RESET)
    zero = api_limits.Bucket(limit=0, remaining=0, used=0, reset=RESET)
    assert over.used_percent() == 100.0
    assert under.used_percent() == 0.0
    assert zero.used_percent() is None


def seed_counters(tmp_path: Path, payload: str) -> Path:
    folder = tmp_path / "gh-reads" / "acme__widgets"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / COUNTERS_FILE
    path.write_text(payload, encoding="utf-8")
    return path


def test_limits_reports_persisted_conditional_counters(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("ROTISSERIE_CACHE_DIR", str(tmp_path))
    seed_counters(tmp_path, '{"requests": 7, "hits": 5}')
    code, out, _ = invoke(monkeypatch, ["limits"])
    assert code == 0
    assert "conditional: 5 of 7 revalidations answered 304" in out
    # Cumulative-only file: hourly history is absent, never fabricated.
    assert "conditional hourly: no hourly history recorded yet" in out


def test_limits_json_includes_persisted_conditional_counters(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("ROTISSERIE_CACHE_DIR", str(tmp_path))
    seed_counters(tmp_path, '{"requests": 7, "hits": 5}')
    code, out, _ = invoke(monkeypatch, ["limits", "--json"])
    assert code == 0
    result = json.loads(out)
    assert result["rate_limits"]["conditional"] == {
        "requests": 7,
        "hits": 5,
        "current_hour": None,
        "trailing_24h": None,
        "hourly_since": None,
    }


def test_limits_treats_absent_or_corrupt_conditional_counters_as_zero(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("ROTISSERIE_CACHE_DIR", str(tmp_path))
    seeded = seed_counters(tmp_path, "not json")
    code, out, _ = invoke(monkeypatch, ["limits"])
    assert code == 0
    assert "conditional: 0 of 0 revalidations answered 304" in out

    seeded.unlink()
    code, out, _ = invoke(monkeypatch, ["limits", "--json"])
    assert code == 0
    result = json.loads(out)
    assert result["rate_limits"]["conditional"] == {
        "requests": 0,
        "hits": 0,
        "current_hour": None,
        "trailing_24h": None,
        "hourly_since": None,
    }


def test_limits_reports_hourly_conditional_buckets(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("ROTISSERIE_CACHE_DIR", str(tmp_path))
    seed_counters(
        tmp_path,
        json.dumps(
            {
                "requests": 7,
                "hits": 5,
                "buckets": [
                    {"hour": "2026-11-23T12:00:00Z", "requests": 3, "hits": 2},
                    {"hour": "2026-11-23T13:00:00Z", "requests": 4, "hits": 3},
                ],
            }
        ),
    )
    code, out, _ = invoke(monkeypatch, ["limits"])
    assert code == 0
    assert (
        "conditional hourly: 3 of 4 answered 304 this hour; "
        "5 of 7 in the last 24h (buckets since 2026-11-23T12:00:00Z)" in out
    )

    code, out, _ = invoke(monkeypatch, ["limits", "--json"])
    assert code == 0
    conditional = json.loads(out)["rate_limits"]["conditional"]
    assert conditional["current_hour"] == {"requests": 4, "hits": 3}
    assert conditional["trailing_24h"] == {"requests": 7, "hits": 5}
    assert conditional["hourly_since"] == "2026-11-23T12:00:00Z"


def test_doctor_rate_limit_stops_probing_and_reports_when_it_can_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    code, out, calls = invoke(
        monkeypatch,
        ["doctor", "--fix"],
        blocked=GitHubRateLimitError("GitHub's API rate limit is exhausted."),
    )
    assert code == 4
    assert len(calls) == 2
    assert calls[0].startswith("repos/acme/widgets/contents/factory-stats.json")
    assert calls[1] == "rate_limit"
    assert "GitHub API: GitHub's API rate limit is exhausted" in out
    assert "12 checks not run because GitHub is rate limited" in out
    assert "Earliest known retry:" in out
    assert "in 25m 00s" in out
    assert "Repairs deferred" in out
    assert "Nothing to repair automatically" not in out


def test_doctor_json_describes_deferred_work_and_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    code, out, _ = invoke(
        monkeypatch,
        ["doctor", "--fix", "--json"],
        blocked=GitHubRateLimitError("GitHub's API rate limit is exhausted."),
    )
    result = json.loads(out)
    assert code == 4
    assert result["rate_limit_block"]["kind"] == "primary_or_unknown"
    assert result["rate_limit_block"]["retry_at"] == datetime.fromtimestamp(RESET, UTC).isoformat()
    assert result["applied"] == []
    assert any(f["check"] == "checks skipped" for f in result["findings"])


def test_secondary_throttle_never_fakes_primary_reset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    code, out, _ = invoke(
        monkeypatch,
        ["doctor"],
        blocked=GitHubRateLimitError("secondary rate limit", secondary=True),
    )
    assert code == 4
    assert "Retry time unknown:" in out
    assert "Earliest known retry:" not in out


def test_retry_after_is_used_in_preference_to_bucket_reset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    code, out, _ = invoke(
        monkeypatch,
        ["doctor"],
        blocked=GitHubRateLimitError(
            "secondary rate limit", secondary=True, retry_after_seconds=90
        ),
    )
    assert code == 4
    assert "in 1m 30s" in out
    assert "GitHub Retry-After" in out


def test_missing_quota_endpoint_keeps_retry_time_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    code, out, calls = invoke(
        monkeypatch,
        ["doctor"],
        blocked=GitHubRateLimitError("primary limit exceeded"),
        quota=GitHubError("quota endpoint unavailable"),
    )
    assert code == 4
    assert calls[-1] == "rate_limit"
    assert "Cannot read GitHub API quota" in out
    assert "Retry time unknown:" in out


def test_rate_limit_classification_keeps_secondary_retry_after() -> None:
    error = _classify("gh: You have exceeded a secondary rate limit. Retry-After: 90 (HTTP 403)")
    assert isinstance(error, GitHubRateLimitError)
    assert error.secondary is True
    assert error.retry_after_seconds == 90


def test_other_command_failure_also_reports_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    code, out, calls = invoke(
        monkeypatch,
        ["status"],
        blocked=GitHubRateLimitError("GitHub's API rate limit is exhausted."),
    )
    assert code == 5
    assert calls[-1] == "rate_limit"
    assert "Earliest known retry:" in out


def test_limits_shows_latest_roster_pass_telemetry(monkeypatch: pytest.MonkeyPatch) -> None:
    """Latest roster pass renders duration + per-source reads in text and JSON."""
    monkeypatch.setattr(
        loops_service,
        "latest_roster_pass",
        lambda github: {
            "at": 1700000000,
            "duration_seconds": 191,
            "reads": {"exclusions": 1, "loop": 2},
        },
    )
    code, out, _ = invoke(monkeypatch, ["limits"])
    assert code == 0
    assert "Latest roster pass (store telemetry)" in out
    assert "3m 11s" in out
    assert "exclusions=1" in out and "loop=2" in out
    # The epoch renders human-readable in text (1700000000 = Nov 14, 2023),
    # never as the raw integer every sibling time field avoids.
    assert "1700000000" not in out
    assert "Recorded at" in out and "Nov 14" in out

    code, out, _ = invoke(monkeypatch, ["limits", "--json"])
    assert code == 0
    result = json.loads(out)
    assert result["roster_pass"]["duration_seconds"] == 191
    assert result["roster_pass"]["reads"] == {"exclusions": 1, "loop": 2}
    # JSON keeps the stored epoch numeric; only the text rendering formats it.
    assert result["roster_pass"]["at"] == 1700000000

    # A malformed epoch renders no fabricated timestamp line.
    monkeypatch.setattr(
        loops_service,
        "latest_roster_pass",
        lambda github: {"at": 0, "duration_seconds": 1, "reads": {}},
    )
    code, out, _ = invoke(monkeypatch, ["limits"])
    assert code == 0
    assert "Recorded at" not in out


def test_limits_roster_pass_zero_state_is_honest(monkeypatch: pytest.MonkeyPatch) -> None:
    """No store/no recorded pass reads as an honest zero state, not a number."""
    code, out, _ = invoke(monkeypatch, ["limits", "--json"])
    assert code == 0
    result = json.loads(out)
    assert result["roster_pass"] is None
    code, out, _ = invoke(monkeypatch, ["limits"])
    assert code == 0
    assert "No roster pass telemetry recorded yet" in out
