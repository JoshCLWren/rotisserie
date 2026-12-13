#!/usr/bin/env python3
"""Read OpenCode provider meters and catalogs; decide which paid models to skip.

One implementation of the documented provider reads, shared by the hourly
factory quota observation artifact, the ``factory_provider_budget`` report and
dispatch candidate filtering:

* ``GET /inference/go/v1/usage`` returns account-level meters for the paid Go
  allowance (``rolling`` 5h, ``weekly``, ``monthly``).
* ``GET /inference/go/v1/models`` and ``GET /inference/v1/models`` publish the
  Go and Zen model catalogs; Go rows carry ``go.monthly_usage`` per plan.

Honesty rules. No documented endpoint reports per-model consumption, and the
Go meters describe the paid allowance only, so free-promo Go models and Zen
models are reported as ``unknown`` rather than a fabricated zero.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

USAGE_URL = "https://opencode.ai/inference/go/v1/usage"
CATALOG_URLS = {
    "go": "https://opencode.ai/inference/go/v1/models",
    "zen": "https://opencode.ai/inference/v1/models",
}
METERS = ("rolling", "weekly", "monthly")
PLANS = ("go", "go-plus", "go-teams")
GO_PREFIX = "opencode-go/"
ZEN_PREFIX = "opencode/"
FREE_MARKERS = ("-free", "contributor")
DEFAULT_MAX_AGE = 60.0
DEFAULT_TIMEOUT = 10.0
MAX_BODY = 5_000_000
MAX_ERROR_BODY = 4096
CACHE_NAME = "factory-provider-budget.json"
USER_AGENT = "rotisserie-provider-budget/1"

FREE_PROMO_NOTE = (
    "Free-promo Go models (for example muse-ember, subq-savant, iceman, beam) sit "
    "outside the paid Go allowance: the account meters never describe them and "
    "their own caps are not published by this API."
)
ZEN_NOTE = (
    "Zen (`opencode/*`) is pay-as-you-go: there is no documented Zen usage meter, "
    "so its consumption and remaining allowance are unknown, not zero."
)
CONSUMPTION_NOTE = (
    "No documented endpoint reports per-model consumption; `consumption` is "
    "always unknown and `monthly_limit_usd` is the published allowance, not usage."
)
PLAN_NOTE = (
    "The usage endpoint does not report the subscription plan; `--plan` selects "
    "which published per-model allowance column is displayed."
)

Fetch = Callable[[str, Mapping[str, str], float], "tuple[int, bytes]"]


class ProviderError(RuntimeError):
    """The provider endpoint could not be read or parsed."""


class CredentialExpired(ProviderError):
    """The provider rejected the configured credential."""


def utc_now() -> datetime:
    """Current UTC time; tests replace this to pin generated timestamps."""
    return datetime.now(UTC)


def iso(value: object) -> str | None:
    """Normalize an ISO-8601 timestamp to UTC ``Z`` form, or None."""
    if not isinstance(value, str) or not value:
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        return None
    return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")


def local_time(value: str) -> str:
    """Render a normalized timestamp in the runner's local zone for humans."""
    moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    local = moment.astimezone()
    suffix = local.tzname() or "local"
    return local.strftime("%Y-%m-%d %H:%M") + f" {suffix}"


def provider_class(runtime_model: str) -> str:
    """Classify a runtime model identifier as ``go`` or ``zen``."""
    if runtime_model.startswith(GO_PREFIX):
        return "go"
    if runtime_model.startswith(ZEN_PREFIX):
        return "zen"
    raise ProviderError(
        f"{runtime_model}: expected a {GO_PREFIX}<model> or {ZEN_PREFIX}<model> identifier"
    )


def model_id(runtime_model: str) -> str:
    """The provider-side identifier without the OpenCode provider prefix."""
    return runtime_model.split("/", 1)[1]


def is_free_promo(runtime_model: str, go_meta: Mapping[str, Any] | None = None) -> bool:
    """Whether a Go model is free-promo rather than part of the paid allowance."""
    if provider_class(runtime_model) != "go":
        return False
    identifier = model_id(runtime_model)
    if any(marker in identifier for marker in FREE_MARKERS):
        return True
    if not isinstance(go_meta, Mapping):
        return False
    return not isinstance(go_meta.get("monthly_usage"), Mapping)


def http_get(url: str, headers: Mapping[str, str], timeout: float) -> tuple[int, bytes]:
    """One bounded request; transport failures become :class:`ProviderError`."""
    request = urllib.request.Request(url, headers=dict(headers))
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read(MAX_BODY + 1)
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, exc.read(MAX_ERROR_BODY)
        except OSError:
            return exc.code, b""
        finally:
            exc.close()
    except TimeoutError as exc:
        raise ProviderError("request timed out") from exc
    except (urllib.error.URLError, OSError) as exc:
        raise ProviderError("request failed") from exc


def _json(status: int, body: bytes, label: str) -> dict[str, Any]:
    if status == 401:
        if b"api_key_expired" in body:
            raise CredentialExpired("provider reports api_key_expired")
        raise CredentialExpired(f"provider rejected the credential (http {status})")
    if status != 200:
        raise ProviderError(f"{label}: http {status}")
    if len(body) > MAX_BODY:
        raise ProviderError(f"{label}: response too large")
    try:
        payload = json.loads(body)
    except (UnicodeDecodeError, ValueError) as exc:
        raise ProviderError(f"{label}: malformed JSON response") from exc
    if not isinstance(payload, dict):
        raise ProviderError(f"{label}: response is not an object")
    return payload


def parse_meters(payload: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """Extract the recognized account meters; unknown shapes are omitted."""
    usage = payload.get("usage")
    if not isinstance(usage, Mapping):
        raise ProviderError("usage: unrecognized response")
    meters: dict[str, dict[str, Any]] = {}
    for name in METERS:
        raw = usage.get(name)
        if not isinstance(raw, Mapping):
            continue
        status = raw.get("status")
        percent = raw.get("percent")
        reset_at = iso(raw.get("resetsAt"))
        if status not in ("ok", "rate-limited"):
            continue
        if type(percent) not in (int, float) or not 0 <= percent <= 100:
            continue
        if reset_at is None:
            continue
        meters[name] = {"status": status, "percent": percent, "resets_at": reset_at}
    if not meters:
        raise ProviderError("usage: no recognized meters")
    return meters


def usage_section(*, env: Mapping[str, str] | None = None, get: Fetch | None = None,
                  timeout: float = DEFAULT_TIMEOUT) -> dict[str, Any]:
    """Read the account meters, converting every failure into an explicit status."""
    environment = os.environ if env is None else env
    observed_at = iso(utc_now().isoformat())
    key = environment.get("OPENCODE_API_KEY", "")
    if not key:
        return {
            "status": "missing",
            "detail": "OPENCODE_API_KEY is not configured",
            "observed_at": observed_at,
            "values": {},
        }
    try:
        status, body = (get or http_get)(
            USAGE_URL,
            {
                "Authorization": f"Bearer {key}",
                "Accept": "application/json",
                "User-Agent": USER_AGENT,
            },
            timeout,
        )
        values = parse_meters(_json(status, body, "usage"))
    except CredentialExpired as exc:
        return {
            "status": "expired",
            "detail": str(exc),
            "observed_at": observed_at,
            "values": {},
        }
    except ProviderError as exc:
        return {
            "status": "error",
            "detail": str(exc),
            "observed_at": observed_at,
            "values": {},
        }
    rate_limited = any(meter["status"] == "rate-limited" for meter in values.values())
    return {
        "status": "rate-limited" if rate_limited else "ok",
        "detail": None,
        "observed_at": observed_at,
        "values": values,
    }


def catalog(provider: str, *, get: Fetch | None = None,
            timeout: float = DEFAULT_TIMEOUT) -> list[dict[str, Any]]:
    """Read one published model catalog; both endpoints are public metadata."""
    url = CATALOG_URLS[provider]
    status, body = (get or http_get)(
        url,
        {"Accept": "application/json", "User-Agent": USER_AGENT},
        timeout,
    )
    payload = _json(status, body, f"models({provider})")
    rows = payload.get("data")
    if not isinstance(rows, list) or not all(
        isinstance(row, Mapping) and isinstance(row.get("id"), str) for row in rows
    ):
        raise ProviderError(f"models({provider}): unrecognized response")
    return [dict(row) for row in rows]


class Budget:
    """One short-TTL, fail-soft read of account meters and published catalogs.

    The cache is a single JSON file written atomically, so a scheduler loop that
    consults the budget on every pass makes at most one bounded pair of requests
    per TTL window. A corrupt or unreadable cache is treated as stale.
    """

    def __init__(
        self,
        *,
        env: Mapping[str, str] | None = None,
        get: Fetch | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        max_age: float = DEFAULT_MAX_AGE,
        cache_file: Path | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.env = os.environ if env is None else env
        self.get = get or http_get
        self.timeout = timeout
        self.max_age = max_age
        self.cache_file = cache_file or default_cache_file()
        self.clock = clock
        self._snapshot: dict[str, Any] | None = None

    def _now(self) -> str:
        return iso(datetime.fromtimestamp(self.clock(), UTC).isoformat())

    def _fresh(self, state: Mapping[str, Any]) -> bool:
        fetched_at = iso(state.get("fetched_at"))
        if fetched_at is None:
            return False
        age = self.clock() - datetime.fromisoformat(
            fetched_at.replace("Z", "+00:00")
        ).timestamp()
        return 0 <= age <= self.max_age

    def _load(self) -> dict[str, Any] | None:
        if self.max_age <= 0 or not self.cache_file.is_file():
            return None
        try:
            state = json.loads(self.cache_file.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            return None
        return state if isinstance(state, dict) and self._fresh(state) else None

    def _store(self, state: Mapping[str, Any]) -> None:
        if self.max_age <= 0:
            return
        pending: Path | None = None
        try:
            self.cache_file.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                "w", encoding="utf-8", dir=self.cache_file.parent, delete=False
            ) as handle:
                pending = Path(handle.name)
                json.dump(state, handle)
            pending.replace(self.cache_file)
        except OSError:
            return
        finally:
            if pending is not None:
                pending.unlink(missing_ok=True)

    def _state(self) -> dict[str, Any]:
        if self._snapshot is not None:
            return self._snapshot
        cached = self._load()
        self._snapshot = cached or {
            "fetched_at": self._now(),
            "usage": usage_section(env=self.env, get=self.get, timeout=self.timeout),
            "catalogs": {},
        }
        if cached is None:
            self._store(self._snapshot)
        return self._snapshot

    def usage(self) -> dict[str, Any]:
        """The cached account-meter section (never raises)."""
        section = self._state()["usage"]
        return dict(section) if isinstance(section, Mapping) else {
            "status": "error",
            "detail": "cached meters unreadable",
            "observed_at": iso(utc_now().isoformat()),
            "values": {},
        }

    def models(self, provider: str) -> list[dict[str, Any]]:
        """The cached catalog for ``go`` or ``zen``; raises on a fresh read failure."""
        state = self._state()
        catalogs = state.setdefault("catalogs", {})
        rows = catalogs.get(provider) if isinstance(catalogs, dict) else None
        if isinstance(rows, list):
            return [dict(row) for row in rows if isinstance(row, Mapping)]
        fetched = catalog(provider, get=self.get, timeout=self.timeout)
        if isinstance(catalogs, dict):
            catalogs[provider] = fetched
            state["fetched_at"] = self._now()
            self._store(state)
        return fetched


def default_cache_file() -> Path:
    """The shared cache path, overridable so Actions jobs can pre-warm it."""
    configured = os.environ.get("FACTORY_PROVIDER_BUDGET_CACHE")
    return Path(configured) if configured else Path(tempfile.gettempdir()) / CACHE_NAME
