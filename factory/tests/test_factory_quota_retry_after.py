"""Refusal headers become an exact capacity end; no header is unknown."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import factory_quota_reset as reset

OBSERVED = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)

def test_relayed_retry_after_is_the_exact_capacity_end():
    """The OpenCode audit plugin prints the provider's own retryAfterMs."""
    line = (
        "[opencode-quota-guard] no retry (quota kind=daily): status=429 "
        "type=provider.rate-limit retry_after_ms=7913000 x_ratelimit_reset=none "
        'message="FreeUsageLimitError"'
    )
    found = reset.from_text("opencode-free", "provider_quota", line, OBSERVED)
    assert (found.kind, found.reset_source) == ("daily", "header")
    assert found.until == OBSERVED + timedelta(seconds=7913)


def test_header_style_retry_after_and_long_generic_throttle_are_not_truncated():
    found = reset.from_text(
        "opencode-free", "provider_throttle", "HTTP 429 retry-after: 84692", OBSERVED
    )
    assert (found.kind, found.reset_source) == ("daily", "header")
    assert found.until == OBSERVED + timedelta(seconds=84692)


def test_free_tier_without_a_duration_is_unknown_not_invented():
    found = reset.from_text("opencode-free", "provider_quota", "HTTP 429", OBSERVED)
    assert found == reset.Reset("throttle", None, "unknown")


def test_refusal_evidence_keeps_relayed_headers():
    plugin = (
        "[opencode-quota-guard] no retry (quota kind=daily): status=429 "
        "retry_after_ms=3000 x_ratelimit_reset=1763769600000"
    )
    assert plugin in reset.refusal_evidence(f"some agent prose\n{plugin}\nmore prose")
    from classify_fixed_model_patterns import json_error_detail

    detail = json_error_detail(
        {
            "type": "error",
            "error": {
                "message": "FreeUsageLimitError",
                "data": {"statusCode": 429, "responseHeaders": {"retry-after": "7913"}},
            },
        }
    )
    assert "FreeUsageLimitError" in detail and "retry-after=7913" in detail
