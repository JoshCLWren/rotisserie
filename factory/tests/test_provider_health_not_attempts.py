"""Provider capacity failures are health events, never attempts on a PR or issue."""

from __future__ import annotations

from datetime import datetime, timedelta

import factory_item_loop as loop

PROVIDER_HEALTH = (
    "provider_quota",
    "provider_throttle",
    "provider_failure",
    "model_unavailable",
    "model_retired_410",
    "no_capacity",
)


def test_provider_health_outcomes_never_consume_attempts_or_loop() -> None:
    now = datetime.fromisoformat("2026-11-25T02:00:00+00:00")
    for outcome in PROVIDER_HEALTH:
        runs = [
            loop.Run(now - timedelta(minutes=index), "review", "m", outcome)
            for index in range(9)
        ]
        assert all(not run.counted for run in runs), outcome
        assert loop.assess("pr:1", runs, now=now) is None, outcome
