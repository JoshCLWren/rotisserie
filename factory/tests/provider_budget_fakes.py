"""Shared fake HTTP layer and catalog fixtures for the provider budget tests."""

from __future__ import annotations

import json

import factory_provider_usage as usage_module

SECRET = "sk-live-8f4b1d-never-print"

PAID_ALLOWANCE = {"go": 100, "go-plus": 200, "go-teams": 105}
CONTRIBUTOR_ALLOWANCE = {"go": 60, "go-plus": 120, "go-teams": 65}


def chat_row(
    *,
    price: float | None = 0.0,
    cache: float | None = 0.0,
    allowance: dict | None | bool = False,
) -> dict:
    """One published catalog row: price is the class signal, never the name.

    ``allowance`` keeps the row's published ``go.monthly_usage``: a dict, an
    explicit ``None`` (the API's free-model shape) or ``False`` (no ``go``
    block at all).
    """
    entry: dict = {"price": price}
    if cache is not None:
        entry["cache"] = {"read": cache}
    row: dict = {
        "type": "chat",
        "capabilities": {"tools": {"supported": True}},
        "cost": {"text": {"input": dict(entry), "output": {"price": price}}},
    }
    if allowance is not False:
        row["go"] = {"monthly_usage": allowance}
    return row


GO_CATALOG = {
    "object": "list",
    "data": [
        {"id": "deepseek-v4.1-flash", **chat_row(price=0.15, cache=0.003,
                                                  allowance=PAID_ALLOWANCE)},
        {"id": "muse-ember-1.1-free", **chat_row(allowance=None)},
        {"id": "subq-savant-1.4-free", **chat_row()},
        {
            "id": "muse-spark-1.3-contributor",
            **chat_row(price=0.1, cache=0.002, allowance=CONTRIBUTOR_ALLOWANCE),
        },
        {"id": "price-missing", "type": "chat", "cost": {"text": {}}},
    ],
}

ZEN_CATALOG = {
    "object": "list",
    "data": [
        {"id": "big-pickle", **chat_row()},
        {"id": "gpt-6-luna", **chat_row(price=0.1)},
    ],
}


def usage_body(*, status: str = "ok", percent: int = 30) -> dict:
    return {
        "usage": {
            "rolling": {
                "status": status, "percent": percent,
                "resetsAt": "2026-12-13T18:00:00.000Z",
            },
            "weekly": {
                "status": "ok", "percent": 50,
                "resetsAt": "2026-12-15T00:00:00.000Z",
            },
            "monthly": {
                "status": "ok", "percent": 40,
                "resetsAt": "2027-01-01T00:00:00.000Z",
            },
        }
    }


class Fake:
    """Route-map HTTP layer; records every request for offline assertions."""

    def __init__(self, routes: dict[str, object]) -> None:
        self.routes = routes
        self.calls: list[tuple[str, dict[str, str], float]] = []

    def __call__(self, url: str, headers: object, timeout: float) -> tuple[int, bytes]:
        self.calls.append((url, dict(headers), timeout))  # type: ignore[arg-type]
        value = self.routes[url]
        if isinstance(value, Exception):
            raise value
        status, body = value  # type: ignore[misc]
        return int(status), body


def routes(usage: object = None, *, go: object = None, zen: object = None) -> dict[str, object]:
    def row(value: object, default: dict) -> object:
        return value if value is not None else (200, json.dumps(default).encode())

    return {
        usage_module.USAGE_URL: usage if usage is not None
        else (200, json.dumps(usage_body()).encode()),
        usage_module.CATALOG_URLS["go"]: row(go, GO_CATALOG),
        usage_module.CATALOG_URLS["zen"]: row(zen, ZEN_CATALOG),
    }


class FakeBudget:
    def __init__(self, value: dict) -> None:
        self.value = value

    def usage(self) -> dict:
        return self.value


def section(status: str) -> dict:
    values = {} if status != "ok" else {
        name: {"status": "ok", "percent": 10, "resets_at": "2026-12-13T18:00:00Z"}
        for name in usage_module.METERS
    }
    return {"status": status, "detail": None if status == "ok" else status,
            "observed_at": "2026-12-13T17:00:00Z", "values": values}


def blocked(*meters: str) -> dict:
    values = {
        name: {
            "status": "rate-limited" if name in meters else "ok",
            "percent": 100 if name in meters else 20,
            "resets_at": "2026-12-13T18:00:00Z",
        }
        for name in usage_module.METERS
    }
    return {"status": "rate-limited", "detail": None,
            "observed_at": "2026-12-13T17:00:00Z", "values": values}


def lane_catalog(*, paid: bool = False) -> dict:
    """Console-shaped catalog the ``opencode-free`` lane actually reads.

    Zen publishes ``big-pickle`` at zero price with no name marker, and the Go
    provider publishes zero-price free-promo models. ``paid`` adds a genuinely
    paid Go model (non-zero price plus a published allowance).
    """
    go_models = {
        "muse-ember-1.1-free": chat_row(allowance=None),
        "subq-savant-1.4-free": chat_row(),
    }
    if paid:
        go_models["deepseek-v4.1-flash"] = chat_row(
            price=0.15, cache=0.003, allowance=PAID_ALLOWANCE
        )
    return {
        "opencode": {"models": {"big-pickle": chat_row()}},
        "opencode-go": {"models": go_models},
    }
