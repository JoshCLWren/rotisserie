"""Verify an exact, hard-free boost at reservation and again at inference.

A worker ID, a model name ending in "free", historical output and a free-tier
allowance are not proof that this execution route is free. Only the named
authenticated OpenCode catalog or an explicitly free endpoint contract is
accepted. Ordinary scheduling and manual pins never enter this path.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections.abc import Mapping, Sequence
from decimal import Decimal, InvalidOperation
from typing import Any

from factory_model_boost import Boost


class RedlineUnavailable(ValueError):
    """A designated redline attempt must stop rather than substitute."""


_FREE_ENDPOINT_PREFIX = {
    "openrouter-free": "openrouter/",
}


def hard_free_route(source: str, model: str) -> bool:
    """Can this *route* establish free execution? Not a price or admission check."""
    if not model or any(c.isspace() for c in model) or model in {"auto", "*"}:
        return False
    if source == "opencode-free":
        return model.startswith(("opencode-go/", "opencode/")) and bool(model.split("/", 1)[1])
    return source in _FREE_ENDPOINT_PREFIX and model.endswith(":free")


def _zero_tree(value: object) -> bool:
    """Every published cost (including optional cache/tier costs) must be zero."""
    if isinstance(value, Mapping):
        return all(_zero_tree(v) for v in value.values())
    if isinstance(value, list):
        return all(_zero_tree(v) for v in value)
    try:
        number = Decimal(str(value))
        return number.is_finite() and number == 0
    except (ValueError, InvalidOperation):
        return False


def exact_free(source: str, requested: str, catalog: object) -> tuple[str, str]:
    """Resolve an exact canonical ID and qualified runtime, never a sibling."""
    if not hard_free_route(source, requested) or not isinstance(catalog, Mapping):
        raise RedlineUnavailable("no current hard-free catalog for the requested route")
    if source == "opencode-free":
        from factory_opencode_go import free_models_with_provider

        provider, bare = requested.split("/", 1)
        # A qualified route must be free on *that* provider, even when both
        # Go and Zen publish the very same bare ID at different prices.
        one = {provider: catalog.get(provider)}
        if free_models_with_provider(one).get(bare) == provider:
            cost = one[provider]["models"][bare]["cost"]
            if _zero_tree(cost):
                return bare, requested
    elif source == "openrouter-free":
        from factory_published_model_catalog import catalog_model_ids

        prefix = _FREE_ENDPOINT_PREFIX[source]
        for model in catalog_model_ids(source, catalog):
            if requested not in (model, prefix + model) or not model.endswith(":free"):
                continue
            rows = [
                r for r in catalog.get("data", [])
                if isinstance(r, Mapping) and r.get("id") == model
            ]
            # Only the exact published :free endpoint is admissible. Also
            # reject contradictory or incomplete published pricing.
            pricing = rows[0].get("pricing") if len(rows) == 1 else None
            if isinstance(pricing, Mapping) and {"prompt", "completion"} <= pricing.keys():
                if _zero_tree(pricing):
                    return model, prefix + model
    raise RedlineUnavailable("requested pair is absent, not executable, or not verifiably free")


def assignment_target(assignment: Mapping[str, Any], source: str, worker: str) -> Boost | None:
    if "redline" not in assignment:
        return None
    from factory_fleet_switch import disabled_providers
    from factory_model_boost import targets_for_worker

    marker = assignment["redline"]
    if not isinstance(marker, dict) or set(marker) != {"source", "model", "until"}:
        raise RedlineUnavailable("invalid redline assignment")
    if marker["source"] != source or source in disabled_providers():
        raise RedlineUnavailable("redline source is disabled or differs from assignment")
    until = marker["until"]
    if until is not None and (type(until) is not int or until <= time.time()):
        raise RedlineUnavailable("redline boost expired or invalid")
    for boost in targets_for_worker(source, worker):
        if boost.model == marker["model"] and boost.until == until and boost.source == source:
            return boost
    raise RedlineUnavailable("redline no longer applies to this worker and exact target")


def confirm(
    target: Boost, catalog: object, exclusions: Mapping[str, list[str]], authors: Sequence[str],
) -> dict[str, Any]:
    from factory_fleet_switch import disabled_models
    from factory_redline_cooldown import redline_blocked
    from factory_review_model_guard import self_review

    source = target.source
    model, runtime = exact_free(source, target.model, catalog)
    if any(s == source and name in (model, runtime) for s, name in disabled_models()):
        raise RedlineUnavailable("redline model was disabled")
    if redline_blocked(source, model, exclusions) or self_review(runtime, authors):
        raise RedlineUnavailable("redline has a hard exclusion or conflicts with review independence")
    return {
        "mode": "exact", "source": source, "model": model, "runtime_model": runtime,
        "redline": True, "boost_until": target.until, "selection_reason": "exact free redline",
    }


def pin_config(config: dict[str, Any], runtime: str) -> dict[str, Any]:
    """Pin OpenCode v2's built-in and configured utility agents, not just main."""
    provider, _, _model = runtime.partition("/")
    config["model"] = runtime
    agents = config.setdefault("agents", {})
    for name in sorted(set(agents) | {"title", "compaction", "summary", "build", "plan", "general", "explore"}):
        agents.setdefault(name, {})["model"] = runtime
    # Provider policies are evaluated in order. Existing restrictive rules
    # stay last, so an operator deny is never loosened. Image generation
    # independently selects an image model; it is outside a coding redline.
    config["policies"] = [
        {"action": "provider.use", "resource": "*", "effect": "deny"},
        {"action": "provider.use", "resource": provider, "effect": "allow"},
        *(rule for rule in config.get("policies", [])
          if rule.get("action") != "provider.use" or rule.get("effect") != "allow"),
        {"action": "tool.use", "resource": "subagent:*", "effect": "deny"},
        {"action": "websearch.use", "resource": "*", "effect": "deny"},
        {"action": "tool.use", "resource": "websearch:*", "effect": "deny"},
        {"action": "tool.use", "resource": "generate_image*", "effect": "deny"},
        {"action": "tool.use", "resource": "image_generate*", "effect": "deny"},
    ]
    # V2 custom subagents can declare a different model in project files.
    # Disable launching those in this attempt, preserving all other permissions.
    config.setdefault("permissions", []).append(
        {"action": "subagent", "resource": "*", "effect": "deny"}
    )
    return config


def launch_config(config: dict[str, Any], runtime: str, source: str | None = None) -> dict[str, Any]:
    rows = json.loads(os.environ.get("FACTORY_RESERVED_PAIRS") or "[]")
    if not any(row.get("redline") is True for row in rows):
        return config
    if (len(rows) != 1 or rows[0].get("mode") != "exact" or rows[0].get("runtime_model") != runtime
            or (source is not None and rows[0].get("source") != source)):
        raise RedlineUnavailable("redline configuration differs from exact reservation")
    return pin_config(config, runtime)


def launch(source: str, model: str, runtime_model: str) -> None:
    assignment = json.loads(os.environ["FACTORY_ASSIGNMENT"])
    rows = json.loads(os.environ["FACTORY_RESERVED_PAIRS"])
    if not isinstance(assignment, dict) or not isinstance(rows, list) or len(rows) != 1:
        raise RedlineUnavailable("redline requires one exact trusted reservation")
    target = assignment_target(assignment, source, os.environ["FACTORY_WORKER"])
    if target is None or not isinstance(rows[0], dict):
        raise RedlineUnavailable("redline assignment or reservation is missing")
    expected = rows[0]
    from factory_redline_project import check_project

    check_project(runtime_model)
    if source == "opencode-free":
        from factory_opencode_go import catalog

        fresh = catalog()
    elif source == "openrouter-free":
        from factory_published_model_catalog import published_catalog

        fresh = published_catalog(source)
    else:
        raise RedlineUnavailable("no verified hard-free launch route")
    checked = confirm(
        target, fresh, json.loads(os.environ["FACTORY_MODEL_EXCLUSIONS"]),
        json.loads(os.environ.get("FACTORY_REVIEW_AUTHORS") or "[]"),
    )
    if (
        any(expected.get(k) != checked[k] for k in ("source", "model", "runtime_model", "redline", "boost_until", "mode"))
        or (model, runtime_model) != (checked["model"], checked["runtime_model"])
        or not target.active(int(time.time()))
    ):
        raise RedlineUnavailable("redline selection expired or changed before launch")


if __name__ == "__main__":
    with __import__("contextlib").suppress(ImportError):
        __import__("factory_crash").install()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("launch", "config"))
    for flag in ("source", "model", "runtime-model"):
        parser.add_argument("--" + flag, required=(flag == "runtime-model"))
    args = parser.parse_args()
    try:
        if args.command == "config":
            print(json.dumps(launch_config(json.load(sys.stdin), args.runtime_model, args.source)))
        else:
            launch(args.source, args.model, args.runtime_model)
    except (ValueError, OSError, TypeError, RuntimeError, KeyError) as exc:
        print(f"Redline unavailable: {exc}", file=sys.stderr)
        sys.exit(1)
