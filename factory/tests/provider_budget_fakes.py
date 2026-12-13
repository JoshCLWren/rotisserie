"""Shared fake HTTP layer and fixtures for the provider budget tests."""

from __future__ import annotations

import json

import factory_provider_usage as usage_module

SECRET = "sk-live-8f4b1d-never-print"

GO_CATALOG = {
    "object": "list",
    "data": [
        {
            "id": "deepseek-v4.1-flash",
            "type": "chat",
            "go": {"monthly_usage": {"go": 100, "go-plus": 200, "go-teams": 105}},
        },
        {"id": "muse-ember-1.1-free", "type": "chat", "go": {"training": False}},
        {"id": "subq-savant-1.4-free", "type": "chat", "go": {}},
    ],
}

ZEN_CATALOG = {
    "object": "list",
    "data": [
        {"id": "gpt-6-luna", "type": "chat", "cost": {"text": {}}},
        {"id": "deepseek-v4.1-flash-free", "type": "chat", "cost": {"text": {}}},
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


def free_catalog() -> dict:
    def model() -> dict:
        return {
            "type": "chat",
            "capabilities": {"tools": {"supported": True}},
            "cost": {"text": {"input": {"price": 0, "cache": {}}, "output": {"price": 0}}},
        }

    return {"opencode-go": {"models": {"free-a": model(), "free-b": model()}}}
