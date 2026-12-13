#!/usr/bin/env python3
"""Report OpenCode Go allowance and Zen/Go model limits for the factory.

The CLI over :mod:`factory_provider_usage`; one HTTP implementation serves the
hourly observation artifact, this report and dispatch filtering.

Exit codes are the scheduler contract:
0 at least one selected model is usable (or nothing was selected),
2 every selected model is blocked by the account meters,
3 the provider credential is missing or expired,
4 an endpoint or parse error prevented an answer.

Honesty rules. No documented endpoint reports per-model consumption, and the
Go meters describe the paid allowance only. Free-promo Go models and Zen models
are therefore reported as ``unknown`` rather than a fabricated zero.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from factory_provider_usage import (
    CLASSIFICATION_NOTE,
    CONSUMPTION_NOTE,
    DEFAULT_MAX_AGE,
    DEFAULT_TIMEOUT,
    FREE_PROMO_NOTE,
    GO_PREFIX,
    METERS,
    PLAN_NOTE,
    PLANS,
    PROVIDER_IDS,
    ZEN_NOTE,
    ZEN_PREFIX,
    Budget,
    ProviderError,
    classify_model,
    iso,
    local_time,
    model_id,
    provider_class,
    utc_now,
)

SCHEMA_VERSION = 1
DEFAULT_PLAN = "go"
EXIT_USABLE = 0
EXIT_BLOCKED = 2
EXIT_CREDENTIAL = 3
EXIT_ERROR = 4


def _verdict(meters: Mapping[str, Any], *, kind: str) -> tuple[str, str]:
    """Return the ``usable`` verdict and its reason for one classified model."""
    if kind == "zen":
        return "unknown", "Zen consumption is not published; the Go meters do not apply"
    if kind == "other":
        return "unknown", "not an OpenCode Go or Zen model; the Go meters do not apply"
    if kind == "unknown":
        return "unknown", "no published price or allowance metadata; never treated as paid"
    if kind == "free":
        return "usable", "free-promo model outside the paid Go allowance; its own caps are separate"
    if meters.get("status") not in ("ok", "rate-limited"):
        return "unknown", f"account meters unavailable ({meters.get('status')})"
    values = meters.get("values")
    blocked = sorted(
        (name, meter)
        for name, meter in (values.items() if isinstance(values, Mapping) else ())
        if isinstance(meter, Mapping) and meter.get("status") == "rate-limited"
    )
    if blocked:
        name, meter = blocked[0]
        return (
            "blocked",
            f"Go {name} limit reached ({meter.get('percent')}%); resets {meter.get('resets_at')}",
        )
    if not isinstance(values, Mapping) or not values:
        return "unknown", "account meters unavailable (empty)"
    percents = [
        float(meter["percent"])
        for meter in values.values()
        if isinstance(meter, Mapping) and type(meter.get("percent")) in (int, float)
    ]
    peak = max(percents) if percents else 0.0
    return "usable", f"paid Go allowance below its limits (peak {peak:g}%)"


def model_record(
    runtime_model: str,
    *,
    meters: Mapping[str, Any],
    row: Mapping[str, Any] | None,
    plan: str,
) -> dict[str, Any]:
    """Join one model with the published allowance and the account-meter verdict."""
    provider = provider_class(runtime_model)
    identifier = model_id(runtime_model)
    go_meta = row.get("go") if isinstance(row, Mapping) else None
    go_meta = go_meta if isinstance(go_meta, Mapping) else {}
    kind = classify_model(PROVIDER_IDS[provider], row)
    free_promo = kind == "free"
    by_plan: dict[str, float] = {}
    raw_usage = go_meta.get("monthly_usage")
    if provider == "go" and isinstance(raw_usage, Mapping):
        by_plan = {
            name: float(limit)
            for name, limit in raw_usage.items()
            if name in PLANS and type(limit) in (int, float)
        }
    if kind == "zen":
        limit: float | None = None
        limit_note = "Zen publishes no per-model monthly allowance"
    elif kind == "free":
        limit = None
        limit_note = "zero-price model with no published paid allowance"
    elif kind == "unknown":
        limit = None
        limit_note = "no published price metadata"
    elif by_plan:
        limit = by_plan.get(plan)
        limit_note = "published Go allowance for the selected plan"
    else:
        limit = None
        limit_note = "model is not in the published Go catalog"
    usable, reason = _verdict(meters, kind=kind)
    return {
        "id": identifier,
        "runtime_model": runtime_model,
        "provider": provider,
        "class": kind,
        "free_promo": free_promo,
        "catalog_listed": row is not None,
        "monthly_limit_usd": limit,
        "monthly_limit_by_plan": by_plan,
        "monthly_limit_note": limit_note,
        "consumption": "unknown",
        "applicable_meters": list(METERS) if kind == "paid-go" else [],
        "usable": usable,
        "reason": reason,
    }


def report(
    selectors: Sequence[str],
    *,
    want_all: bool,
    budget: Budget,
    plan: str,
) -> dict[str, Any]:
    """Build the stable JSON payload for any selector, including ``--all``."""
    meters = budget.usage()
    published: dict[str, dict[str, dict[str, Any]]] = {}

    def rows_for(provider: str) -> dict[str, dict[str, Any]]:
        if provider not in published:
            published[provider] = {
                str(row["id"]): row for row in budget.models(provider)
            }
        return published[provider]

    if want_all:
        requested = [
            *(f"{GO_PREFIX}{identifier}" for identifier in rows_for("go")),
            *(f"{ZEN_PREFIX}{identifier}" for identifier in rows_for("zen")),
        ]
    else:
        requested = list(selectors)
    models = [
        model_record(
            runtime_model,
            meters=meters,
            row=rows_for(provider_class(runtime_model)).get(model_id(runtime_model)),
            plan=plan,
        )
        for runtime_model in requested
    ]
    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": iso(utc_now().isoformat()),
        "plan": {"name": plan, "assumed": True, "note": PLAN_NOTE},
        "meters": meters,
        "models": models,
        "notes": [CLASSIFICATION_NOTE, FREE_PROMO_NOTE, ZEN_NOTE, CONSUMPTION_NOTE],
    }


def exit_code(payload: Mapping[str, Any]) -> int:
    """Map a report to the documented scheduler exit codes."""
    meters = payload.get("meters")
    status = meters.get("status") if isinstance(meters, Mapping) else None
    if status in ("missing", "expired"):
        return EXIT_CREDENTIAL
    if status == "error":
        return EXIT_ERROR
    models = payload.get("models")
    usable = [
        model for model in (models if isinstance(models, list) else [])
        if isinstance(model, Mapping)
    ]
    if not usable:
        return EXIT_USABLE
    if any(model.get("usable") == "usable" for model in usable):
        return EXIT_USABLE
    if all(model.get("usable") == "blocked" for model in usable):
        return EXIT_BLOCKED
    return EXIT_USABLE


def blocked_paid_models(
    runtime_models: Iterable[str],
    *,
    classification: Mapping[str, str] | None = None,
    budget: Budget | None = None,
) -> dict[str, str]:
    """Paid Go models to skip while an account meter is rate-limited.

    ``classification`` is the catalog-derived map from
    :func:`factory_provider_usage.classify_catalog`. Only models classified
    ``paid-go`` are skipped; unknown, free, Zen and other models are never
    skipped, so a caller without catalog data (or an adopter that never
    shipped it) keeps old behaviour. The model name is never consulted.

    Fail-open: a missing or expired credential, an endpoint error, or a model
    set without paid Go models returns no exclusions, so dispatch never stalls
    on unavailable budget data. Setting ``FACTORY_PROVIDER_BUDGET=off``
    disables the consult entirely.
    """
    if os.environ.get("FACTORY_PROVIDER_BUDGET") == "off":
        return {}
    classes = classification or {}
    paid = [
        identifier for identifier in runtime_models
        if classes.get(identifier) == "paid-go"
    ]
    if not paid:
        return {}
    try:
        meters = (budget or Budget()).usage()
    except Exception:  # fail open: unavailable budget data never stalls dispatch
        return {}
    if meters.get("status") not in ("ok", "rate-limited"):
        return {}
    values = meters.get("values")
    blocked = sorted(
        name
        for name, meter in (values.items() if isinstance(values, Mapping) else ())
        if isinstance(meter, Mapping) and meter.get("status") == "rate-limited"
    )
    if not blocked:
        return {}
    first = next(name for name in METERS if name in blocked)
    reason = (
        f"Go {first} allowance is rate-limited; free, Zen and unclassified models "
        "are unaffected"
    )
    return {identifier: reason for identifier in paid}


def human_table(payload: Mapping[str, Any]) -> str:
    """Compact human rendering: account meters, then one row per model."""
    meters = payload.get("meters") or {}
    values = meters.get("values") if isinstance(meters, Mapping) else {}
    lines = [
        f"OpenCode provider budget — plan {payload['plan']['name']} (assumed), "
        f"meters {meters.get('status')}",
    ]
    detail = meters.get("detail") if isinstance(meters, Mapping) else None
    if detail:
        lines.append(f"  detail: {detail}")
    for name in METERS:
        meter = (values or {}).get(name)
        if not isinstance(meter, Mapping):
            lines.append(f"  {name:<8} unknown  (not reported)")
            continue
        lines.append(
            f"  {name:<8} {meter['status']:<12} {meter['percent']:>3g}%  "
            f"resets {local_time(str(meter['resets_at']))}"
        )
    lines.append("")
    lines.append(
        f"{'MODEL':<40} {'PROV':<5} {'FREE':<5} {'LIMIT':>7}  {'USABLE':<8} NOTE"
    )
    for model in payload.get("models") or []:
        limit = model.get("monthly_limit_usd")
        rendered = "unknown" if limit is None else f"${limit:g}"
        lines.append(
            f"{model['runtime_model']:<40} {model['provider']:<5} "
            f"{'yes' if model['free_promo'] else 'no':<5} {rendered:>7}  "
            f"{model['usable']:<8} {model['reason']}"
        )
    for note in payload.get("notes") or []:
        lines.append("")
        lines.append(f"note: {note}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Report OpenCode Go account meters and Zen/Go model allowances.",
        epilog=(
            "Exit codes: 0 at least one selected model is usable (or nothing was "
            "selected); 2 every selected model is blocked by the account meters; "
            "3 the provider credential is missing or expired; 4 endpoint or parse "
            "error."
        ),
    )
    parser.add_argument("--model", action="append", default=[], metavar="PROVIDER/MODEL",
                        help="runtime model identifier, repeatable")
    parser.add_argument("--all", action="store_true", help="report every published model")
    parser.add_argument("--json", action="store_true", help="emit the scheduler payload")
    parser.add_argument("--plan", choices=PLANS, default=DEFAULT_PLAN,
                        help="published allowance column to display (assumed)")
    parser.add_argument("--max-age", type=float, default=DEFAULT_MAX_AGE, metavar="SECONDS",
                        help="cache freshness window; 0 disables the cache")
    parser.add_argument("--cache", type=Path, help="cache file path")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, metavar="SECONDS")
    args = parser.parse_args(argv)
    if not args.all and not args.model:
        # Nothing was requested: never touch the provider endpoints.
        if args.json:
            print(json.dumps({
                "schema_version": SCHEMA_VERSION,
                "generated_at": iso(utc_now().isoformat()),
                "plan": {"name": args.plan, "assumed": True, "note": PLAN_NOTE},
                "meters": {
                    "status": "missing", "detail": "no selector requested",
                    "observed_at": iso(utc_now().isoformat()), "values": {},
                },
                "models": [],
                "notes": ["nothing requested; pass --model or --all"],
            }, indent=2))
        else:
            print("factory provider budget: pass --model provider/model or --all")
        return EXIT_USABLE
    for runtime_model in args.model:
        try:
            provider_class(runtime_model)
        except ProviderError as exc:
            print(f"factory provider budget: {exc}", file=sys.stderr)
            return EXIT_ERROR
    budget = Budget(
        max_age=args.max_age, cache_file=args.cache, timeout=args.timeout
    )
    try:
        payload = report(args.model, want_all=args.all, budget=budget, plan=args.plan)
    except ProviderError as exc:
        print(f"factory provider budget: {exc}", file=sys.stderr)
        return EXIT_ERROR
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=False))
    else:
        print(human_table(payload))
    return exit_code(payload)


if __name__ == "__main__":
    with __import__("contextlib").suppress(ImportError):
        __import__("factory_crash").install()
    raise SystemExit(main())
