#!/usr/bin/env python3
"""OpenCode factory lane, authenticated to the console catalog (Go and Zen)."""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

SOURCE = "opencode-free"  # Keep existing worker IDs, claims and store history.
PROVIDER = "opencode-go"
ZEN_PROVIDER = "opencode"
PREFERRED = "hy4-flash-free"
CATALOG_URL = "https://opencode.ai/console/api/v1/models"


class GoCatalogError(ValueError):
    """Go-account access or free capacity was not established."""


def catalog(env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Require a console catalog that exposes OpenCode Go or the regular provider."""
    key = (os.environ if env is None else env).get("OPENCODE_API_KEY", "")
    if not key:
        raise GoCatalogError("Go account key missing")
    request = urllib.request.Request(
        CATALOG_URL, headers={
            "Authorization": f"Bearer {key}", "Accept": "application/json",
            "User-Agent": "Rotisserie-factory-Go/1",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            if response.status != 200:
                raise GoCatalogError("Go workspace model list unauthorized")
            body = response.read(5_000_001)
    except (OSError, urllib.error.URLError, TimeoutError) as exc:
        raise GoCatalogError("Go workspace model list request failed") from exc
    if len(body) > 5_000_000:
        raise GoCatalogError("Go catalog too large")
    try:
        payload = json.loads(body)
    except (ValueError, UnicodeError) as exc:
        raise GoCatalogError("Go catalog invalid") from exc
    if not isinstance(payload, dict) or not any(
        isinstance(payload.get(provider), dict) for provider in (PROVIDER, ZEN_PROVIDER)
    ):
        raise GoCatalogError("Credential does not expose an OpenCode catalog")
    return payload


def _zero(value: object) -> bool:
    if value is None or isinstance(value, bool):
        return False
    try:
        return Decimal(str(value)) == 0
    except (InvalidOperation, ValueError):
        return False


def _free_for(payload: Mapping[str, Any], provider_id: str) -> list[str]:
    provider = payload.get(provider_id)
    models = provider.get("models") if isinstance(provider, dict) else None
    if not isinstance(models, dict):
        return []
    eligible: list[str] = []
    for model_id, model in models.items():
        if not isinstance(model_id, str) or not model_id or not isinstance(model, dict):
            continue
        capabilities = model.get("capabilities")
        tools = capabilities.get("tools") if isinstance(capabilities, dict) else None
        if (
            model.get("type") != "chat"
            or not isinstance(tools, dict)
            or tools.get("supported") is not True
        ):
            continue
        costs = model.get("cost")
        text = costs.get("text") if isinstance(costs, dict) else None
        inp = text.get("input") if isinstance(text, dict) else None
        out = text.get("output") if isinstance(text, dict) else None
        if not isinstance(inp, dict) or not isinstance(out, dict):
            continue
        cache = inp.get("cache", {})
        if (
            _zero(inp.get("price")) and _zero(out.get("price"))
            and isinstance(cache, dict)
            and all(_zero(value) for value in cache.values())
        ):
            eligible.append(model_id)
    return sorted(eligible)


def free_models_with_provider(payload: Mapping[str, Any]) -> dict[str, str]:
    """Zero-cost chat models from both OpenCode console providers.

    One console token exposes both the Go workspace and the regular `opencode`
    catalog. The factory may use either; the stored source stays
    ``opencode-free`` so leases, claims and track-record keys do not split.
    """
    found: dict[str, str] = {}
    for provider_id in (PROVIDER, ZEN_PROVIDER):
        for model in _free_for(payload, provider_id):
            found.setdefault(model, provider_id)
    return found


def free_models(payload: Mapping[str, Any]) -> list[str]:
    return sorted(free_models_with_provider(payload))


def choose(
    payload: Mapping[str, Any],
    worker: str,
    rotation: int = 0,
    excluded: set[str] | None = None,
    required_model: str | None = None,
    boosted: set[str] | None = None,
) -> dict[str, str]:
    catalog = free_models_with_provider(payload)
    available = [model for model in catalog if model not in (excluded or set())]
    if not available:
        raise GoCatalogError("No zero-cost OpenCode coding models outside cooldown")
    if not worker.isdecimal() or int(worker) < 1:
        raise GoCatalogError("Invalid worker")
    eager = set(boosted or ()) & set(available)
    if eager:
        # An eager offer takes the lane while it is free. Another worker that
        # already reserved it will not see it here, so the rest fall back.
        available = [model for model in available if model in eager]
    if required_model is not None:
        # Exact owner-directed manual invocation, never auto-substitute a
        # paid model, another free model, or a cooled-down model.
        provider_id, _, model_id = required_model.partition("/")
        if provider_id not in (PROVIDER, ZEN_PROVIDER) or catalog.get(model_id) != provider_id:
            raise GoCatalogError("Unsupported exact OpenCode model")
        if model_id not in available:
            raise GoCatalogError("Required free OpenCode model unavailable or cooling")
        model = model_id
    else:
        # One slot per provider+model pair: rank the eligible models by track
        # record, then give each worker slot its own model. Consecutive slots
        # must never stack on the same pair.
        from factory_model_track_record import MIN_TRIALS, records

        found = records()
        tried = [
            model
            for model in available
            if (record := found.get((SOURCE, model))) is not None
            and record.trials >= MIN_TRIALS
            and record.successes > 0
        ]
        tried.sort(
            key=lambda model: (
                -(found[(SOURCE, model)].successes / found[(SOURCE, model)].trials),
                model,
            )
        )
        untried = []
        for model in available:
            if model in tried:
                continue
            record = found.get((SOURCE, model))
            if record is not None and record.proven_bad and model not in eager:
                continue
            untried.append(model)
        ordered = tried + sorted(untried)
        # An operator boost is an eager offer: try it before the spread.
        ordered.sort(key=lambda model: 0 if model in eager else 1)
        slot = int(worker) % 100
        # Per-tick rotation over the ordered eligible set: successive ticks
        # for one worker visit every model before any repeats, while the
        # worker slot still spreads concurrent workers in the same tick.
        offset = rotation % len(ordered)
        model = ordered[(slot + rotation) % len(ordered)]
        why = (
            f"slot spread: {len(ordered)} eligible models; worker slot {slot}; "
            f"rotation offset {offset}/{len(ordered)} at tick {rotation}"
        )
        if model in eager:
            why = (
                f"boosted offer; worker slot {slot}; "
                f"rotation offset {offset}/{len(ordered)} at tick {rotation}"
            )
    provider_id = catalog[model]
    return {"source": SOURCE, "provider": provider_id, "model": model,
            "runtime_model": f"{provider_id}/{model}", "reason": "verified-free-model",
            **({"selection_reason": why} if required_model is None else {})}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--worker", required=True)
    parser.add_argument("--rotation", type=int, default=0)
    parser.add_argument("--exclusions-file", type=Path)
    parser.add_argument("--catalog-json", type=Path)
    parser.add_argument("--catalog-output", type=Path)
    parser.add_argument("--required-model")
    args = parser.parse_args()
    try:
        payload = json.loads(args.catalog_json.read_text()) if args.catalog_json else catalog()
        if not isinstance(payload, dict) or not any(
            isinstance(payload.get(provider), dict)
            for provider in (PROVIDER, ZEN_PROVIDER)
        ):
            raise GoCatalogError("OpenCode catalog missing")
        state = json.loads(args.exclusions_file.read_text()) if args.exclusions_file else {}
        values = state.get(SOURCE, []) if isinstance(state, dict) else None
        if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
            raise GoCatalogError("Invalid model cooldown snapshot")
        selected = choose(payload, args.worker, args.rotation, set(values), args.required_model)
        if args.catalog_output:
            args.catalog_output.write_text(json.dumps(payload), encoding="utf-8")
            args.catalog_output.chmod(0o600)
        print(json.dumps(selected, sort_keys=True))
        return 0
    except (OSError, ValueError, KeyError) as exc:
        print(f"OpenCode Go unavailable: {exc}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    with __import__("contextlib").suppress(ImportError):
        __import__("factory_crash").install()
    raise SystemExit(main())
