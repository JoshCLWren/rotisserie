"""Live cooldowns are independent of historical reliability counts."""

from datetime import UTC, datetime
from typing import cast

import pytest

from rotisserie.factory_console.github import GitHub, Obj
from rotisserie.factory_console.service.live_health import model_health, read_current
from rotisserie.factory_console.tracker import Clock

NOW = datetime(2026, 12, 8, 15, tzinfo=UTC)
LATER = "2026-12-08T16:00:00+00:00"
EARLIER = "2026-12-08T14:00:00+00:00"


def test_missing_or_cleared_live_health() -> None:
    assert model_health(None, "a", "x", NOW) == ({"status": "unknown"}, False)
    assert model_health({"providers": {}}, "a", "x", NOW) == (
        {"status": "no active cooldown"},
        False,
    )


def test_a_direct_health_read_never_starts_a_workflow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rendering a report must not dispatch the label claim workflow."""
    monkeypatch.delenv("FACTORY_TURSO_URL", raising=False)
    monkeypatch.delenv("FACTORY_STATE_SQLITE", raising=False)

    class NoReads:
        def repo_api(self, *_args: object, **_kwargs: object) -> Obj:
            raise AssertionError("a report started a GitHub read")

        def workflow_run(self, *_args: object, **_kwargs: object) -> str:
            raise AssertionError("a report started a workflow")

    assert (
        read_current(
            cast(GitHub, NoReads()),
            Clock(now=lambda: NOW, sleep=lambda _: None),
            via="direct",
        )
        is None
    )


def test_model_health_is_exact_pair_and_ignores_expired_waits() -> None:
    data: Obj = {
        "providers": {
            "a": {
                "health": [
                    {"model": "x", "status": "cooling", "until": LATER},
                    {"model": "y", "status": "cooling", "until": EARLIER},
                    {"model": "retired", "status": "retired"},
                ],
                "fibonacci": [
                    {"kind": "worker", "model": "y", "until": LATER},
                    {"kind": "model", "model": "z", "until": LATER},
                ],
            }
        }
    }
    assert model_health(data, "a", "x", NOW)[0]["cooldown_until"] == LATER
    assert model_health(data, "a", "y", NOW)[0]["status"] == "no active cooldown"
    assert model_health(data, "a", "z", NOW)[0]["status"] == "cooling"
    assert model_health(data, "b", "x", NOW)[0]["status"] == "no active cooldown"
    assert model_health(data, "a", "retired", NOW)[0]["status"] == "retired"


def test_account_and_pool_scope_are_not_confused() -> None:
    account: Obj = {
        "providers": {"a": {"capacity": [{"scope": "account", "model": "x", "until": LATER}]}}
    }
    pool: Obj = {
        "providers": {"a": {"capacity": [{"scope": "pool", "model": "x", "until": LATER}]}}
    }
    assert model_health(account, "a", "sibling", NOW)[0]["status"] == "cooling"
    assert model_health(pool, "a", "sibling", NOW)[0]["status"] == (
        "pool limited (eligibility unknown)"
    )
    assert model_health(pool, "a", "x", NOW)[0]["status"] == "cooling"
