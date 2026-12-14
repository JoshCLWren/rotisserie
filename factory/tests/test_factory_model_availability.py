"""On-demand free-model availability: parse, cache, persist, and gate dispatch."""

from __future__ import annotations

import json
import urllib.error
from datetime import UTC, datetime, timedelta
from email.message import Message
from pathlib import Path

import pytest

import factory_model_availability as availability
import factory_quota_probe as probe
import factory_state_operations as operations
import factory_turso_backoff as backoff
import factory_turso_exports as exports
from factory_health_cooldown import end_sql
from tests import turso_support as support

OBSERVED = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)


class Response:
    def __init__(self, status: int = 200) -> None:
        self.status = status

    def __enter__(self) -> Response:
        return self

    def __exit__(self, *args: object) -> None:
        return None


def headers(**values: str) -> Message:
    found = Message()
    for name, value in values.items():
        found[name.replace("_", "-")] = value
    return found


def opener(*, code: int = 200, **values: str):  # type: ignore[no-untyped-def]
    def call(request):  # type: ignore[no-untyped-def]
        if code == 200:
            return Response()
        raise urllib.error.HTTPError(request.full_url, code, "refused", headers(**values), None)

    return call


def probe_pair(**kwargs):  # type: ignore[no-untyped-def]
    return probe.probe_once(
        "opencode-free",
        "opencode-go/subq-savant-1.4-free",
        OBSERVED,
        env={"OPENCODE_API_KEY": "test-key"},
        **kwargs,
    )


def test_retry_after_seconds_is_the_exact_boundary() -> None:
    found = probe_pair(opener=opener(code=429, Retry_After="7913"))
    assert found.status == "limited"
    assert found.basis == "retry-after"
    assert found.reset is not None
    assert found.reset.until == OBSERVED + timedelta(seconds=7913)
    assert found.reset.kind == "daily"


def test_retry_after_http_date_is_the_exact_boundary() -> None:
    found = probe_pair(opener=opener(code=429, Retry_After="Sun, 13 Dec 2026 13:00:00 GMT"))
    assert found.status == "limited" and found.basis == "retry-after"
    assert found.reset is not None
    assert found.reset.until == datetime(2026, 12, 13, 13, 0, tzinfo=UTC)


def test_x_ratelimit_reset_epoch_milliseconds_is_the_exact_boundary() -> None:
    epoch = int((OBSERVED + timedelta(hours=3)).timestamp() * 1000)
    found = probe_pair(opener=opener(code=429, **{"X_RateLimit_Reset": str(epoch)}))
    assert found.status == "limited" and found.basis == "x-ratelimit-reset"
    assert found.reset is not None
    assert int(found.reset.until.timestamp()) == epoch // 1000


@pytest.mark.parametrize(
    ("code", "values", "basis"),
    [
        (429, {}, "unknown"),
        (401, {}, "blocked"),
        (403, {}, "blocked"),
        (429, {"Retry_After": "-5"}, "unknown"),
        (429, {"Retry_After": str(40 * 24 * 3600)}, "unknown"),
        (429, {"Retry_After": "1" + "0" * 30}, "unknown"),
        (429, {"Retry_After": "soon"}, "unknown"),
        (429, {"X_RateLimit_Reset": str(10**30)}, "unknown"),
    ],
)
def test_missing_absurd_or_blocked_is_unknown_without_a_duration(
    code: int, values: dict[str, str], basis: str
) -> None:
    found = probe_pair(opener=opener(code=code, **values))
    assert found.basis == basis
    assert found.reset is None


def test_microsecond_epoch_is_accepted_without_overflow() -> None:
    until = OBSERVED + timedelta(hours=3)
    micro = int(until.timestamp() * 1_000_000)
    found = probe_pair(opener=opener(code=429, **{"X_RateLimit_Reset": str(micro)}))
    assert found.basis == "x-ratelimit-reset" and found.reset is not None
    assert int(found.reset.until.timestamp()) == int(until.timestamp())


def test_zero_retry_after_is_available_now_not_an_error() -> None:
    found = probe_pair(opener=opener(code=429, Retry_After="0"))
    assert found.basis == "retry-after" and found.reset is not None
    assert found.reset.until == OBSERVED


def test_automatic_inference_probe_keeps_its_one_hour_throttle_ceiling() -> None:
    found = probe._inference(
        "nvidia",
        "vendor/model",
        "throttle",
        {"NVIDIA_API_KEY": "test-key"},
        OBSERVED,
        opener(code=429, Retry_After="84692"),
    )
    assert found is not None and found.kind == "throttle"
    assert found.until == OBSERVED + timedelta(hours=1)


def test_success_means_available_now() -> None:
    found = probe_pair(opener=opener())
    assert (found.status, found.basis, found.reset) == ("available", "available", None)


def test_one_request_per_model_per_cache_window(tmp_path: Path) -> None:
    cache = tmp_path / "probe.json"
    calls: list[str] = []

    def counting(request):  # type: ignore[no-untyped-def]
        calls.append(request.full_url)
        raise urllib.error.HTTPError(
            request.full_url, 429, "refused", headers(Retry_After="60"), None
        )

    first = probe_pair(opener=counting, cache=cache)
    second = probe_pair(opener=counting, cache=cache)
    assert first == second and len(calls) == 1
    other = probe.probe_once(
        "opencode-free",
        "opencode/hy4-flash-free",
        OBSERVED,
        env={"OPENCODE_API_KEY": "test-key"},
        opener=counting,
        cache=cache,
    )
    assert other.status == "limited" and len(calls) == 2


def test_targets_default_to_the_configured_boosts(monkeypatch: pytest.MonkeyPatch) -> None:
    import factory_model_boost

    monkeypatch.setenv(
        "FACTORY_REPO_VARS",
        json.dumps(
            {
                "FACTORY_BOOSTED_MODELS": json.dumps(
                    [
                        {
                            "source": "opencode-free",
                            "model": "opencode-go/subq-savant-1.4-free",
                            "until": int(datetime.now(UTC).timestamp()) + 3600,
                        }
                    ]
                )
            }
        ),
    )
    assert availability.targets() == [
        ("opencode-free", "opencode-go/subq-savant-1.4-free")
    ]
    assert factory_model_boost.snapshot()


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    with support.bound("file", tmp_path / "state.sqlite", monkeypatch) as (db, repo):
        yield db, repo


def test_timed_answer_keeps_the_stored_capacity_end(store) -> None:
    db, repo = store
    # The export publishes only cooldowns that are still active, so the answer
    # must be observed now: a fixed date silently expires the fixture.
    observed = datetime.now(UTC).replace(microsecond=0)
    until = observed + timedelta(seconds=84692)
    assert until > datetime.now(UTC)
    found = backoff.record_availability(
        repo,
        [
            {
                "source": "opencode-free",
                "model": "subq-savant-1.4-free",
                "status": "limited",
                "available_after": until.isoformat(),
                "basis": "x-ratelimit-reset",
                "kind": "daily",
            }
        ],
        observed,
    )
    assert found == {"timed": 1, "available": 0, "unknown": 0, "rows": 1}
    (health,) = db.read(
        "SELECT status, last_outcome, cooldown_until FROM factory_model_health",
    )
    assert (health["status"], health["last_outcome"]) == ("cooling", "provider_quota")
    assert health["cooldown_until"] == int(until.timestamp())
    stored = db.read(f"SELECT {end_sql()} AS until FROM factory_model_health")[0]["until"]
    assert stored == int(until.timestamp())
    published = exports.export_backoffs(repo)
    assert published["providers"]["opencode-free"]["health"][0]["until"] == until.isoformat()
    assert published["providers"]["opencode-free"]["health"][0]["basis"] == "x-ratelimit-reset"


def test_unknown_answer_stores_the_basis_and_no_boundary(store) -> None:
    db, repo = store
    found = backoff.record_availability(
        repo,
        [
            {
                "source": "opencode-free",
                "model": "muse-ember-1.1-free",
                "status": "limited",
                "available_after": None,
                "basis": "unknown",
                "kind": "daily",
            }
        ],
        OBSERVED,
    )
    assert found["unknown"] == 1
    (health,) = db.read(
        "SELECT status, last_outcome, cooldown_until FROM factory_model_health"
    )
    assert health["status"] == "unknown"
    assert health["last_outcome"] == "provider_quota:unknown"
    assert health["cooldown_until"] is None
    published = exports.export_backoffs(repo)
    assert published["providers"]["opencode-free"]["availability"][0]["basis"] == "unknown"


def test_catalog_model_selection_skips_a_model_until_its_boundary() -> None:
    from factory_opencode_go import choose

    def model() -> dict[str, object]:
        return {
            "type": "chat",
            "capabilities": {"tools": {"supported": True}},
            "cost": {"text": {"input": {"price": 0, "cache": {}}, "output": {"price": 0}}},
        }

    payload = {
        "opencode-go": {
            "models": {
                "subq-savant-1.4-free": model(),
                "muse-ember-1.1-free": model(),
            }
        }
    }
    cooling = choose(payload, "1", excluded={"subq-savant-1.4-free"})
    assert cooling["model"] == "muse-ember-1.1-free"
    resumed = {choose(payload, str(worker), excluded=set())["model"] for worker in (1, 2)}
    assert resumed == {"subq-savant-1.4-free", "muse-ember-1.1-free"}


def _boost(monkeypatch: pytest.MonkeyPatch) -> str:
    import factory_model_boost

    monkeypatch.setenv(
        "FACTORY_REPO_VARS",
        json.dumps(
            {
                "FACTORY_BOOSTED_MODELS": json.dumps(
                    [
                        {
                            "source": "opencode-free",
                            "model": "opencode-go/subq-savant-1.4-free",
                            "until": int(datetime.now(UTC).timestamp()) + 3600,
                        }
                    ]
                )
            }
        ),
    )
    return next(iter(factory_model_boost.worker_targets()))


def test_boosted_free_model_is_skipped_by_its_own_capacity_boundary(store, monkeypatch) -> None:
    db, repo = store
    worker = _boost(monkeypatch)
    support.use_roster(monkeypatch, {worker: ("opencode-free", "")})
    until = int((datetime.now(UTC) + timedelta(hours=2)).timestamp())
    db.batch(
        [
            (
                "INSERT INTO factory_model_health (repo, source, model, status, last_outcome,"
                " cooldown_until, updated_at) VALUES (:repo, 'opencode-free',"
                " 'subq-savant-1.4-free', 'cooling', 'provider_quota', :until, unixepoch())",
                {"repo": repo, "until": until},
            )
        ]
    )
    kept, rejected = operations.filter_workers(repo, [worker])
    assert kept == []
    assert rejected and "redline pair not admitted" in rejected[0]
    db.batch(
        [
            (
                "UPDATE factory_model_health SET cooldown_until = unixepoch() - 1",
                {},
            )
        ]
    )
    kept, _rejected = operations.filter_workers(repo, [worker])
    assert kept == [worker]
    assert exports.export_model_exclusions(repo).get("opencode-free", []) == []


def test_paid_provider_budget_does_not_skip_a_free_promo(store, monkeypatch) -> None:
    db, repo = store
    worker = _boost(monkeypatch)
    support.use_roster(monkeypatch, {worker: ("opencode-free", "")})
    db.batch(
        [
            (
                "INSERT INTO factory_provider_budget (repo, source, concurrency_limit,"
                " daily_limit, updated_at) VALUES (:repo, 'nvidia', 1, 1, unixepoch())",
                {"repo": repo},
            )
        ]
    )
    kept, _rejected = operations.filter_workers(repo, [worker])
    assert kept == [worker]
