"""Stored exemption evidence must not weaken any normal selector or a hard stop."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".github/scripts"))
import factory_redline_cooldown as redline
import factory_turso_exports as exports

from tests import turso_support as support

SOURCE, TARGET, OTHER = "opencode-free", "hot-free", "other-free"


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv(
        "FACTORY_BOOSTED_MODELS", json.dumps([{"source": SOURCE, "model": "opencode-go/" + TARGET}])
    )
    with support.bound("file", tmp_path / "state.sqlite", monkeypatch) as bound:
        yield bound


def test_store_allows_only_exact_typed_soft_backoff_and_expiry_restores_it(store, monkeypatch):
    db, repo = store
    for model in (TARGET, OTHER):
        support.backoff(
            db, repo, "model", source=SOURCE, model=model, outcome="work_failure", retry_in=360
        )
    before = exports.export_model_exclusions(repo)
    assert redline.model_exclusions(SOURCE, before) == {TARGET, OTHER}
    assert redline.model_exclusions(SOURCE, before, redline_model=TARGET) == {OTHER}
    assert not redline.redline_blocked(SOURCE, "opencode-go/" + TARGET, before)
    assert redline.redline_blocked(SOURCE, OTHER, before)
    monkeypatch.setenv("FACTORY_BOOSTED_MODELS", "[]")
    assert redline.redline_blocked(SOURCE, TARGET, before)
    assert redline.model_exclusions(SOURCE, exports.export_model_exclusions(repo)) == {
        TARGET,
        OTHER,
    }
    assert redline.SOFT + SOURCE not in exports.export_model_exclusions(repo)


@pytest.mark.parametrize(
    "cause",
    [
        "provider_quota",
        "provider_throttle",
        "provider_failure",
        "model_retired_410",
        "unknown_failure",
        "model_policy_violation",
    ],
)
def test_hard_or_unknown_health_wins_over_soft_backoff(store, cause):
    db, repo = store
    support.backoff(
        db, repo, "model", source=SOURCE, model=TARGET, outcome="work_failure", retry_in=300
    )
    support.health(
        db,
        repo,
        SOURCE,
        TARGET,
        "retired" if cause == "model_retired_410" else "cooling",
        300,
        outcome=cause,
    )
    projection = exports.export_model_exclusions(repo)
    assert redline.redline_blocked(SOURCE, TARGET, projection)
    assert TARGET in redline.model_exclusions(SOURCE, projection, redline_model=TARGET)


@pytest.mark.parametrize("kind", ["account", "suspended", "disabled_source", "disabled_model"])
def test_source_denial_suspension_and_a_manual_switch_win(store, monkeypatch, kind):
    db, repo = store
    support.backoff(
        db,
        repo,
        "model",
        source=SOURCE,
        model=TARGET,
        outcome="agent_timeout",
        retry_in=300,
        detail={"suspended": kind == "suspended"},
    )
    if kind == "account":
        support.backoff(db, repo, "provider", source=SOURCE, outcome="provider_quota")
    if kind == "disabled_source":
        monkeypatch.setenv("FACTORY_DISABLED_PROVIDERS", SOURCE)
    if kind == "disabled_model":
        monkeypatch.setenv("FACTORY_DISABLED_MODELS", f"{SOURCE}=opencode-go/{TARGET}")
    assert redline.redline_blocked(SOURCE, TARGET, exports.export_model_exclusions(repo))


def test_untyped_and_missing_store_snapshot_cannot_grant_redline(store):
    assert redline.redline_blocked(SOURCE, TARGET, {})
    assert redline.redline_blocked(SOURCE, TARGET, {SOURCE: [TARGET]})
    assert redline.redline_blocked(SOURCE, TARGET, {redline.CHECKED: [SOURCE], SOURCE: [TARGET]})


def test_boost_does_not_rewrite_track_record_or_waive_later_cooldown(store, monkeypatch):
    import factory_model_track_record as track
    from factory_track_record_cooldown import heat

    bad = track.Record(0, 1000, "all", 1000)
    monkeypatch.setattr(track, "records", lambda *args: {(SOURCE, TARGET): bad})
    assert track.proven_bad(SOURCE, [TARGET]) == {TARGET}
    assert heat(SOURCE, TARGET, "agent_timeout") is None


@pytest.mark.parametrize(
    ("source", "qualified", "bare"),
    [
        ("opencode-free", "opencode/hot-free", "hot-free"),
        ("opencode-free", "opencode-go/hot-free", "hot-free"),
        ("openrouter-free", "openrouter/vendor/model:free", "vendor/model:free"),
        ("experiential-free", "experiential/vendor/model:free", "vendor/model:free"),
    ],
)
def test_both_adapter_qualified_and_durable_model_ids_use_same_hard_and_soft_evidence(
    store, monkeypatch, source, qualified, bare
):
    db, repo = store
    monkeypatch.setenv(
        "FACTORY_BOOSTED_MODELS", json.dumps([{"source": source, "model": qualified}])
    )
    support.backoff(
        db, repo, "model", source=source, model=bare, outcome="agent_timeout", retry_in=300
    )
    projection = exports.export_model_exclusions(repo)
    for model in (bare, qualified):
        assert not redline.redline_blocked(source, model, projection)
    support.health(db, repo, source, bare, "cooling", 300, outcome="provider_quota")
    projection = exports.export_model_exclusions(repo)
    for model in (bare, qualified):
        assert redline.redline_blocked(source, model, projection)
    assert redline.redline_blocked(source, "unrecognized-vendor/" + bare, projection)


@pytest.mark.parametrize(
    ("cause", "blocked"),
    [
        ("environment_failure", False),
        ("provider_failure", True),
        ("provider_quota", True),
        ("provider_throttle", True),
        ("unknown", True),
    ],
)
def test_exact_model_may_waive_only_a_known_soft_provider_cooldown(store, cause, blocked):
    db, repo = store
    support.backoff(db, repo, "provider", source=SOURCE, outcome=cause)
    projection = exports.export_model_exclusions(repo)
    assert redline.redline_blocked(SOURCE, TARGET, projection) is blocked
