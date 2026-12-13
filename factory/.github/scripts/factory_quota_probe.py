#!/usr/bin/env python3
"""Read a provider's real reset time once after a quota or throttle refusal.

OpenCode hides the refusal headers, so after a capacity refusal the trusted
worker step may ask the provider once. OpenRouter answers from its key
endpoint without inference. Other providers in factory_provider_registry get
one 1-token request with the endpoint, model and extra headers OpenCode uses.
A source whose request headers are not known is never probed.

Only parsed numbers leave this module: no key, header block, URL or exception
text is printed. A 401 or 403 is a blocked probe, never a reset signal. The
first answer per source (automatic path) or per source/model (on-demand path)
is cached in the run's probe file, so later calls reuse it instead of spending
another request.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

from factory_quota_reset import (
    DAILY,
    MAX_RESET_SECONDS,
    THROTTLE,
    Reset,
    clamp,
    next_daily_reset,
    policy,
)

OPENROUTER_KEY_URL = "https://openrouter.ai/api/v1/key"
# OpenCode Go and Zen publish OpenAI-compatible inference endpoints on models.dev.
OPENCODE_INFERENCE = {
    "opencode-go": "https://opencode.ai/inference/go/openai/v1",
    "opencode": "https://opencode.ai/inference/openai/v1",
}
BASIS_RETRY_AFTER = "retry-after"
BASIS_RESET_HEADER = "x-ratelimit-reset"
BASIS_UNKNOWN = "unknown"
BASIS_BLOCKED = "blocked"
BASIS_AVAILABLE = "available"
# OpenCode adds these to NVIDIA requests (packages/core/src/plugin/provider/nvidia.ts).
# Its per-session x-opencode-* headers carry no credential and are not replicated.
OPENCODE_HEADERS = {"nvidia": {"HTTP-Referer": "https://opencode.ai/", "X-Title": "opencode"}}
USER_AGENT = "rotisserie-factory-quota-probe/1"
TIMEOUT = 15.0

Opener = Callable[[urllib.request.Request], Any]


def _open(request: urllib.request.Request) -> Any:
    return urllib.request.urlopen(request, timeout=TIMEOUT)


def _bounded_seconds(value: float) -> float | None:
    if value != value or value in (float("inf"), float("-inf")):
        return None
    return value if 0 <= value <= MAX_RESET_SECONDS else None


def reset_from_headers_with_basis(
    headers: Mapping[str, str], observed: datetime
) -> tuple[datetime | None, str]:
    """The header's reset time and which header supplied it.

    A negative, non-finite or absurd value is not evidence: it returns no time
    and the caller records ``unknown`` rather than guessing a duration.
    """
    lowered = {str(k).lower(): str(v).strip() for k, v in headers.items()}
    retry_after = lowered.get("retry-after", "")
    if retry_after:
        try:
            seconds = _bounded_seconds(float(retry_after))
        except ValueError:
            try:
                until = parsedate_to_datetime(retry_after).astimezone(UTC)
            except (TypeError, ValueError):
                return None, ""
            if 0 <= (until - observed).total_seconds() <= MAX_RESET_SECONDS:
                return until, BASIS_RETRY_AFTER
            return None, ""
        if seconds is None:
            return None, ""
        return observed + timedelta(seconds=seconds), BASIS_RETRY_AFTER
    for name in ("x-ratelimit-reset", "x-ratelimit-reset-requests"):
        value = lowered.get(name, "")
        if not value:
            continue
        try:
            number = float(value)
        except ValueError:
            from factory_quota_reset import wait_seconds

            seconds = wait_seconds(f"try again in {value}")
            if seconds is not None and _bounded_seconds(seconds) is not None:
                return observed + timedelta(seconds=seconds), BASIS_RESET_HEADER
            continue
        if number > 1e12:
            until = datetime.fromtimestamp(number / 1000, UTC)
        elif number > 1e9:
            until = datetime.fromtimestamp(number, UTC)
        else:
            bounded = _bounded_seconds(number)
            if bounded is None:
                return None, ""
            until = observed + timedelta(seconds=bounded)
        if 0 <= (until - observed).total_seconds() <= MAX_RESET_SECONDS:
            return until, BASIS_RESET_HEADER
        return None, ""
    return None, ""


def reset_from_headers(headers: Mapping[str, str], observed: datetime) -> datetime | None:
    """Retry-After (seconds or HTTP date) or X-RateLimit-Reset (ms, s or delta)."""
    return reset_from_headers_with_basis(headers, observed)[0]


def _openrouter(env: Mapping[str, str], observed: datetime, opener: Opener) -> Reset | None:
    key = env.get("OPENROUTER_API_KEY", "")
    if not key:
        return None
    request = urllib.request.Request(
        OPENROUTER_KEY_URL,
        headers={
            "Authorization": f"Bearer {key}",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        },
    )
    try:
        with opener(request) as response:
            body = json.loads(response.read(100_000))
    except OSError, urllib.error.URLError, ValueError:
        return None
    data = body.get("data") if isinstance(body, dict) else None
    usage = data.get("free_model_daily_requests") if isinstance(data, dict) else None
    remaining = usage.get("remaining") if isinstance(usage, dict) else None
    if isinstance(remaining, int) and not isinstance(remaining, bool) and remaining <= 0:
        return Reset(DAILY, next_daily_reset(observed), "key_endpoint")
    return None


def _inference(
    source: str, model: str, kind: str, env: Mapping[str, str], observed: datetime, opener: Opener
) -> Reset | None:
    from factory_provider_registry import PROVIDERS, missing_credentials

    spec = PROVIDERS.get(source)
    if spec is None or missing_credentials(spec, env):
        return None
    endpoint = spec.endpoint
    if spec.additional_credentials:
        endpoint = endpoint.replace("{account_id}", env["CLOUDFLARE_ACCOUNT_ID"])
    body = json.dumps(
        {
            "model": model,
            "max_tokens": 1,
            "messages": [{"role": "user", "content": "."}],
        }
    ).encode()
    headers = {
        "Authorization": f"Bearer {env[spec.credential]}",
        "Content-Type": "application/json",
        "User-Agent": USER_AGENT,
        **dict(spec.headers),
        **OPENCODE_HEADERS.get(source, {}),
    }
    request = urllib.request.Request(
        endpoint.rstrip("/") + "/chat/completions",
        data=body,
        headers=headers,
        method="POST",
    )
    try:
        with opener(request):
            return None
    except urllib.error.HTTPError as refusal:
        if refusal.code != 429:
            return None
        until = reset_from_headers(dict(refusal.headers or {}), observed)
    except OSError, urllib.error.URLError, ValueError:
        return None
    if until is None:
        return None
    return Reset(kind, clamp(observed, until, kind), "header")


def _cache_entry(cache: Path | None, key: str, observed: datetime) -> dict[str, Any] | None:
    if cache is None or not cache.is_file():
        return None
    try:
        state = json.loads(cache.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None
    entry = state.get(key) if isinstance(state, dict) else None
    if not isinstance(entry, dict) or entry.get("probed_at", 0) + 24 * 3600 < observed.timestamp():
        return None
    return entry


def _remember_entry(
    cache: Path | None, key: str, observed: datetime, payload: Mapping[str, Any]
) -> None:
    if cache is None:
        return
    try:
        state = json.loads(cache.read_text(encoding="utf-8")) if cache.is_file() else {}
    except OSError, ValueError:
        state = {}
    if not isinstance(state, dict):
        state = {}
    state[key] = {"probed_at": int(observed.timestamp()), **payload}
    cache.write_text(json.dumps(state), encoding="utf-8")


@dataclass(frozen=True)
class ProbeResult:
    """One on-demand availability answer; never carries a header block or credential."""

    status: str  # available, limited, blocked, unknown
    reset: Reset | None
    basis: str
    http_status: int | None = None


def _opencode_provider(model: str) -> str:
    prefix, _, _name = model.partition("/")
    return prefix if prefix in OPENCODE_INFERENCE else "opencode-go"


def _probe_target(
    source: str, model: str, env: Mapping[str, str]
) -> tuple[str, str, dict[str, str], str] | None:
    """Endpoint, credential, extra headers and the upstream model id for one pair."""
    if source == "opencode-free":
        provider = _opencode_provider(model)
        bare = model.split("/", 1)[1] if provider in model else model
        key = env.get("OPENCODE_API_KEY", "")
        if not key:
            return None
        return OPENCODE_INFERENCE[provider], key, {}, bare
    from factory_provider_registry import PROVIDERS, missing_credentials

    spec = PROVIDERS.get(source)
    if spec is None or missing_credentials(spec, env):
        return None
    endpoint = spec.endpoint
    if spec.additional_credentials:
        endpoint = endpoint.replace("{account_id}", env["CLOUDFLARE_ACCOUNT_ID"])
    return endpoint, env[spec.credential], dict(spec.headers), model


def probe_once(
    source: str,
    model: str,
    observed: datetime,
    *,
    env: Mapping[str, str] | None = None,
    opener: Opener | None = None,
    cache: Path | None = None,
) -> ProbeResult:
    """Ask a provider once for one model's availability, reusing the run cache.

    Only one request per source/model per cache window. The answer records
    ``unknown`` when no header supplies a duration: it never invents one.
    """
    key = f"{source}/{model}"
    entry = _cache_entry(cache, key, observed)
    if entry is not None:
        until = int(entry.get("reset_at") or 0)
        return ProbeResult(
            str(entry.get("status") or "unknown"),
            None
            if not until
            else Reset(
                str(entry.get("kind") or THROTTLE),
                datetime.fromtimestamp(until, UTC),
                str(entry.get("reset_source") or "header"),
            ),
            str(entry.get("basis") or BASIS_UNKNOWN),
            int(entry["http_status"]) if entry.get("http_status") is not None else None,
        )
    env = os.environ if env is None else env
    target = _probe_target(source, model, env)
    if target is None:
        return ProbeResult("unknown", None, "no-credentials")
    endpoint, key_value, extra_headers, bare = target
    body = json.dumps(
        {
            "model": bare,
            "max_tokens": 1,
            "messages": [{"role": "user", "content": "."}],
        }
    ).encode()
    headers = {
        "Authorization": f"Bearer {key_value}",
        "Content-Type": "application/json",
        "User-Agent": USER_AGENT,
        # Console inference requires a session id; it carries no identity or secret.
        "x-opencode-session": str(uuid.uuid4()),
        **extra_headers,
    }
    request = urllib.request.Request(
        endpoint.rstrip("/") + "/chat/completions", data=body, headers=headers, method="POST"
    )
    opener = opener or _open
    try:
        with opener(request) as response:
            code = int(getattr(response, "status", 200) or 200)
            result = (
                ProbeResult("available", None, BASIS_AVAILABLE, code)
                if 200 <= code < 300
                else ProbeResult("unknown", None, f"http-{code}", code)
            )
    except urllib.error.HTTPError as refusal:
        code = int(refusal.code)
        if code == 429:
            until, basis = reset_from_headers_with_basis(dict(refusal.headers or {}), observed)
            if until is None:
                result = ProbeResult("limited", None, BASIS_UNKNOWN, code)
            else:
                from factory_quota_reset import kind_for_hint

                kind = kind_for_hint(source, THROTTLE, (until - observed).total_seconds())
                result = ProbeResult(
                    "limited", Reset(kind, clamp(observed, until, kind), "header"), basis, code
                )
        elif code in (401, 403):
            result = ProbeResult("blocked", None, BASIS_BLOCKED, code)
        else:
            result = ProbeResult("unknown", None, f"http-{code}", code)
    except OSError, urllib.error.URLError, ValueError:
        result = ProbeResult("unknown", None, "transport")
    _remember_entry(
        cache,
        key,
        observed,
        {
            "status": result.status,
            "reset_at": (
                int(result.reset.until.timestamp())
                if result.reset and result.reset.until
                else 0
            ),
            "kind": result.reset.kind if result.reset else "",
            "reset_source": result.reset.reset_source if result.reset else "",
            "basis": result.basis,
            "http_status": result.http_status,
        },
    )
    return result


def _cached(cache: Path | None, source: str, observed: datetime) -> Reset | None | bool:
    entry = _cache_entry(cache, source, observed)
    if entry is None:
        return False
    until = int(entry.get("reset_at") or 0)
    if not until:
        return None
    return Reset(
        str(entry.get("kind") or THROTTLE),
        datetime.fromtimestamp(until, UTC),
        str(entry.get("reset_source") or "header"),
    )


def _remember(cache: Path | None, source: str, observed: datetime, reset: Reset | None) -> None:
    _remember_entry(
        cache,
        source,
        observed,
        {
            "reset_at": int(reset.until.timestamp()) if reset and reset.until else 0,
            "kind": reset.kind if reset else "",
            "reset_source": reset.reset_source if reset else "",
        },
    )


def probe_reset(
    source: str,
    model: str,
    kind: str,
    observed: datetime,
    cache: Path | None,
    env: Mapping[str, str] | None = None,
    opener: Opener | None = None,
) -> Reset | None:
    """At most one probe per source per run; None means use the policy default."""
    cached = _cached(cache, source, observed)
    if cached is not False:
        return cached if isinstance(cached, Reset) else None
    env = os.environ if env is None else env
    opener = opener or _open
    method = policy(source).probe
    if method == "key_endpoint":
        reset = _openrouter(env, observed, opener)
    elif method == "inference":
        reset = _inference(source, model, kind, env, observed, opener)
    else:
        return None
    _remember(cache, source, observed, reset)
    return reset
