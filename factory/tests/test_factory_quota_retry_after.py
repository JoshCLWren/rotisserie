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


def test_header_hint_bounds_before_converting_any_value():
    import factory_quota_probe as probe

    micro = int((OBSERVED + timedelta(hours=3)).timestamp() * 1_000_000)
    assert reset.header_hint(f"x-ratelimit-reset: {micro}", OBSERVED) == (
        OBSERVED + timedelta(hours=3),
        "header",
    )
    assert reset.header_hint(f"x-ratelimit-reset: {10**30}", OBSERVED) == (None, "")
    assert reset.header_hint("retry-after: " + "1" + "0" * 30, OBSERVED) == (None, "")
    assert reset.header_hint("retry-after: -5", OBSERVED) == (None, "")
    assert reset.header_hint("retry-after: 0", OBSERVED) == (OBSERVED, "header")
    assert reset.header_hint("retry-after: soon", OBSERVED) == (None, "")
    assert reset.header_hint(
        "retry-after: Sun, 13 Dec 9999 13:00:00 GMT", OBSERVED
    ) == (None, "")
    assert probe.reset_from_headers_with_basis({"retry-after": "1" + "0" * 30}, OBSERVED) == (
        None,
        probe.BASIS_UNKNOWN,
    )
    assert probe.reset_from_headers_with_basis({"retry-after": "-5"}, OBSERVED) == (
        None,
        probe.BASIS_UNKNOWN,
    )
    assert probe.reset_from_headers_with_basis({"retry-after": "soon"}, OBSERVED) == (
        None,
        probe.BASIS_UNKNOWN,
    )
    assert probe.reset_from_headers_with_basis({"retry-after": "0"}, OBSERVED) == (
        OBSERVED,
        probe.BASIS_RETRY_AFTER,
    )


def test_header_hint_never_raises_for_any_magnitude():
    import factory_quota_probe as probe

    for exponent in range(0, 41):
        huge = "1" + "0" * exponent
        reset.header_hint(f"retry-after: {huge}", OBSERVED)
        reset.header_hint(f"retry_after_ms={huge}", OBSERVED)
        reset.header_hint(f"x-ratelimit-reset={huge}", OBSERVED)
    for value in ("", "soon", "-", "nan", "inf", "1e999", "9" * 400, "-1", "0"):
        probe.reset_from_headers_with_basis({"retry-after": value}, OBSERVED)
        probe.reset_from_headers_with_basis({"x-ratelimit-reset": value}, OBSERVED)
        reset.from_text("opencode-free", "provider_quota", f"retry-after: {value}", OBSERVED)


def test_text_wait_is_bounded_before_conversion_and_never_raises():
    for exponent in range(0, 41):
        text = f"try again in {10**exponent}s"
        found = reset.from_text("nvidia", "provider_quota", text, OBSERVED)
        if exponent <= 6:
            assert found.reset_source == "text"
            assert found.until == reset.clamp(
                OBSERVED, OBSERVED + timedelta(seconds=10**exponent), "throttle"
            )
        else:
            assert found == reset.Reset("throttle", None, "unknown")
        assert (
            reset.wait_seconds(text) is None
            or 0 <= reset.wait_seconds(text) <= reset.MAX_RESET_SECONDS
        )
        for unit in ("m", "h"):
            larger = f"try again in {10**exponent}{unit}"
            reset.from_text("nvidia", "provider_quota", larger, OBSERVED)
            reset.from_text("opencode-free", "provider_throttle", larger, OBSERVED)
            assert (
                reset.wait_seconds(larger) is None
                or 0 <= reset.wait_seconds(larger) <= reset.MAX_RESET_SECONDS
            )
    for value in ("", "soon", "-", "nan", "inf", "1e999", "9" * 400, "-5"):
        for suffix in ("s", "m", "h"):
            text = f"try again in {value}{suffix}"
            reset.from_text("nvidia", "provider_quota", text, OBSERVED)
            reset.from_text("opencode-free", "provider_throttle", text, OBSERVED)
            assert reset.wait_seconds(text) is None
