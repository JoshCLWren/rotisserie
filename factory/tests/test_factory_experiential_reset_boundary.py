"""An attested per-model daily refusal uses its stated reset and cools one pair."""

from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".github" / "scripts"))

import factory_quota_reset as reset  # noqa: E402

OBSERVED = datetime(2026, 12, 17, 2, 42, 1, tzinfo=UTC)
MIDNIGHT = datetime(2026, 12, 18, 0, 0, tzinfo=UTC)


def _line(reset_text: str, *, retry_after_ms: int | None = 300000) -> str:
    header = "" if retry_after_ms is None else f" retry_after_ms={retry_after_ms}"
    return (
        "[opencode-quota-guard] no retry (quota kind=daily): status=429 "
        f"type=provider.rate-limit{header} x_ratelimit_reset=none "
        'message="You\'ve reached the daily free limit for synthetic/model:free. '
        f'{reset_text} Until then, use synthetic/model, billed to your credits."'
    )


def test_stated_daily_reset_beats_an_earlier_generic_retry_after() -> None:
    found = reset.from_text(
        "experiential-free",
        "provider_throttle",
        _line("It resets at 00:00 UTC on Dec 18, in about 21 hours."),
        OBSERVED,
    )
    assert (found.kind, found.reset_source, found.until) == ("daily", "text", MIDNIGHT)


def test_stated_reset_must_be_future_and_bounded() -> None:
    past = reset.from_text(
        "experiential-free",
        "provider_quota",
        "You have reached the daily free limit for synthetic/model:free. "
        "It resets at 00:00 UTC on Dec 16.",
        OBSERVED,
    )
    assert (past.reset_source, past.until) == ("policy", MIDNIGHT)
    far = reset.from_text(
        "experiential-free",
        "provider_quota",
        _line("It resets at 00:00 UTC on Feb 18, 2027."),
        OBSERVED,
    )
    assert far.reset_source == "header"
    assert far.until == OBSERVED + timedelta(seconds=300)


def test_experiential_free_stated_daily_refusal_cools_only_the_exact_model() -> None:
    line = _line("It resets at 00:00 UTC on Dec 18.")
    assert reset.scope("experiential-free", "daily") == "model"
    assert reset.account_kind("experiential-free", "provider_quota", line) == ""


def test_stated_daily_reset_persists_on_the_exact_model_not_the_provider(
    tmp_path, monkeypatch
) -> None:
    import factory_state_operations as operations

    from tests import turso_support as support

    now = datetime.now(UTC)
    midnight = reset.next_daily_reset(now)
    found = reset.from_text(
        "experiential-free",
        "provider_throttle",
        _line(f"It resets at 00:00 UTC on {midnight:%b %d}."),
        now,
    )
    assert (found.reset_source, found.until) == ("text", midnight)
    hint = {
        "source": "experiential-free",
        "model": "synthetic/free",
        "outcome": "provider_quota",
        "kind": found.kind,
        "reset_at": int(found.until.timestamp()),
        "reset_source": found.reset_source,
    }
    outcome = {
        "worker": "7",
        "source": "experiential-free",
        "model": "synthetic/free",
        "outcome_class": "provider_quota",
        "exact_model_proven": False,
        "persisted_work": False,
        "configured": True,
        "quota_hints": [hint],
    }
    support.use_roster(monkeypatch, {"7": ("experiential-free", "")})
    with support.bound("file", tmp_path / "state.sqlite", monkeypatch) as (db, repo):
        assert operations.record_runtime(repo, 123, outcome) is True
        health = db.read(
            "SELECT model, status, last_outcome, cooldown_until FROM factory_model_health"
            " WHERE repo = :repo",
            {"repo": repo},
        )
        assert health == [
            {
                "model": "synthetic/free",
                "status": "cooling",
                "last_outcome": "provider_quota",
                "cooldown_until": int(midnight.timestamp()),
            }
        ]
        assert db.read("SELECT * FROM factory_backoff WHERE repo = :repo", {"repo": repo}) == []
    # A sibling on the same source stays selectable in the same run.
    assert reset.scope("experiential-free", "daily") == "model"
