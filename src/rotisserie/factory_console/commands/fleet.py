from __future__ import annotations

import argparse
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from rotisserie.factory_console import runtime
from rotisserie.factory_console.commands import _shared, availability
from rotisserie.factory_console.commands._shared import (
    Command,
    EXIT_OK,
    Outcome,
    _common,
    discover_models,
)
from rotisserie.factory_console.commands.stats import _count, _load_stats, _window
from rotisserie.factory_console.context import Context, UsageError
from rotisserie.factory_console.github import items, string
from rotisserie.factory_console.service import billing, fleet, model_availability, model_exclusions
from rotisserie.factory_console.tracker import Result
from rotisserie.factory_console.ui import duration, local_time

SWITCH_WORDS = ("disable", "enable")


def _reason(off: fleet.Off | None) -> str:
    if off is None:
        return ""
    return "off" + (f": {off.reason}" if off.reason else "")


def _off_reason(off: fleet.Off | None) -> str | None:
    return (off.reason or None) if off else None


def _switch_words(words: list[str], count: int, usage: str) -> tuple[bool, list[str]] | None:
    if not words or words[0] not in SWITCH_WORDS:
        return None
    if len(words) != count:
        raise UsageError(f"Usage: {usage}")
    return words[0] == "enable", words[1:]


def _report(context: Context, change: fleet.Change, label: str) -> Outcome:
    console = context.console
    if not change.changed:
        console.ok(f"{label} was already {'on' if change.enabled else 'off'}")
    elif change.enabled:
        console.ok(f"{label} turned on", "the next dispatcher tick may use it again")
    else:
        console.ok(
            f"{label} turned off",
            "the next dispatcher tick skips it; running work continues",
        )
        console.note("Stop running work if needed: baste cancel issue:N (or pr:N)")
    return Outcome(Result.COMPLETED, EXIT_OK, change.to_dict())


def cmd_models(context: Context, arguments: argparse.Namespace) -> Outcome:
    usage = "baste models PROVIDER, availability [PROVIDER/MODEL...], disable|enable|boost|unboost"
    if arguments.words[:1] == ["availability"]:
        return availability.cmd_availability(
            context, arguments.words[1:], getattr(arguments, "via", "direct")
        )
    if arguments.words[:1] == ["boost"]:
        return _boost_model(context, arguments)
    if arguments.words[:1] == ["unboost"]:
        return _unboost_model(context, arguments)
    switch = _switch_words(arguments.words, 3, usage)
    if switch is not None:
        enabled, (provider_name, model) = switch
        try:
            change = fleet.set_model(
                context.github,
                provider_name,
                model,
                enabled=enabled,
                reason=arguments.reason,
                now=context.clock.now(),
            )
        except fleet.SwitchError as exc:
            raise UsageError(str(exc)) from None
        return _report(context, change, f"Model {change.model}")
    if len(arguments.words) != 1:
        raise UsageError(f"Usage: baste models PROVIDER, or {usage}")
    if arguments.billing is not None:
        catalog = Path(arguments.billing) if arguments.billing else None
        return _models_billing(context, runtime.resolve_provider(arguments.words[0]), catalog)
    return _list_models(context, arguments.words[0])


def _until_word(until: int | None) -> str:
    if not until:
        return "no expiry"
    return "until " + local_time(datetime.fromtimestamp(until, UTC))


def _boost_model(context: Context, arguments: argparse.Namespace) -> Outcome:
    words = arguments.words[1:]
    if len(words) != 2:
        raise UsageError("Usage: baste models boost PROVIDER MODEL [--until 72h] [--reason TEXT]")
    try:
        change = fleet.set_boost(
            context.github,
            words[0],
            words[1],
            until=arguments.until,
            reason=arguments.reason,
            now=context.clock.now(),
        )
    except fleet.SwitchError as exc:
        raise UsageError(str(exc)) from None
    context.console.ok(
        f"Saved boost for {change.model} on {fleet.display_name(change.provider)}",
        _until_word(change.until) + (f": {change.reason}" if change.reason else ""),
    )
    context.console.note(
        "A redline attempt requires this exact free route and available reservation capacity."
        if change.until and change.until > int(context.clock.now().timestamp())
        else "Not redlining: set --until to a future expiry for this pair."
    )
    return Outcome(Result.COMPLETED, EXIT_OK, change.to_dict())


def _unboost_model(context: Context, arguments: argparse.Namespace) -> Outcome:
    words = arguments.words[1:]
    if len(words) != 2:
        raise UsageError("Usage: baste models unboost PROVIDER MODEL")
    try:
        change = fleet.clear_boost(context.github, words[0], words[1])
    except fleet.SwitchError as exc:
        raise UsageError(str(exc)) from None
    if change.changed:
        context.console.ok(f"Removed the boost on {change.model}")
    else:
        context.console.ok(f"{change.model} was not boosted")
    return Outcome(Result.COMPLETED, EXIT_OK, change.to_dict())


def _qualify(provider: runtime.Provider, model: str) -> str:
    """The full provider-qualified model ID for a recorded model."""
    prefixes = provider.prefixes
    if not prefixes or any(model.startswith(prefix) for prefix in prefixes):
        return model
    return prefixes[0] + model


def _bare(provider: runtime.Provider, model: str) -> str:
    """Strip whichever exact-model prefix the provider uses."""
    for prefix in provider.prefixes:
        if model.startswith(prefix):
            return model[len(prefix) :]
    return model


def _list_models(context: Context, provider_name: str) -> Outcome:
    console = context.console
    provider = runtime.resolve_provider(provider_name)
    stats = _load_stats(context.github)
    record: dict[str, str] = {}
    if stats is not None:
        for entry in items(stats, "models"):
            if string(entry, "source") == provider.source:
                counts = _window(entry, "7d")
                model = string(entry, "model")
                record[_qualify(provider, model)] = (
                    f"{_count(counts, 'delivered')} PRs / {_count(counts, 'runs')} runs"
                )
    models = discover_models(provider)
    known = {model for model, _ in models}
    rows = [[model, record.get(model, ""), origin] for model, origin in models]
    # A model with a track record that the live lists no longer include would be
    # refused by the worker; say so instead of offering it.
    gone = "no longer offered (the worker would refuse it)" if known else "ran in the factory"
    rows += [[model, value, gone] for model, value in record.items() if model not in known]
    switched = fleet.read(context.github)
    boosted = {(item.source, item.model): item for item in fleet.boosts(context.github)}
    listed = {row[0] for row in rows}
    rows += [
        [model, "", "turned off"]
        for (source, model) in switched.models
        if source == provider.source and model not in listed
    ]
    rows.sort(key=lambda row: (row[1] == "", row[0]))
    now = context.clock.now()
    availability = model_availability.read(stats, now) if stats is not None else None

    def boundary(model: str) -> dict[str, Any]:
        return availability.find(provider, model) if availability else {}

    def available(model: str) -> str:
        found = boundary(model)
        try:
            until = datetime.fromisoformat(str(found.get("available_after")))
        except TypeError, ValueError:
            return str(found.get("status") or "") if found else ""
        if until <= now:
            return "now"
        return f"in {duration((until - now).total_seconds())} ({local_time(until)})"

    shown = [
        [
            row[0],
            row[1],
            row[2],
            available(row[0]),
            _reason(switched.model_off(provider.source, row[0])) or "on",
        ]
        for row in rows
    ]
    excluded = model_exclusions.read(stats, context.clock.now()) if stats is not None else None

    def refused(model: str) -> str | None:
        recorded = _bare(provider, model)
        return excluded.reason(provider, recorded, model) if excluded else None

    console.heading(f"{provider.name} models")
    off = switched.provider_off(provider.source)
    if off is not None:
        console.warn(f"{provider.key} is turned off{f': {off.reason}' if off.reason else ''}")
    if not provider.model_prefix:
        console.line("This provider picks its model automatically; use 'auto'.")
    elif not rows:
        console.line("No models discovered. You can still pass an exact model ID.")
    console.table(["Model", "Last 7 days", "Source", "Available", "Switch"], shown)
    console.line()
    for (source, model), item in sorted(boosted.items()):
        if source == provider.source:
            context_note = f" ({item.reason})" if item.reason else ""
            label = (
                "Redline requested"
                if item.until and item.until > int(context.clock.now().timestamp())
                else "Not redlining"
            )
            console.note(f"{label}: {model} {_until_word(item.until)}{context_note}")
    console.note(
        "A listed model is not proof it will run: "
        "the worker checks price and access when it starts."
    )
    return Outcome(
        Result.COMPLETED,
        EXIT_OK,
        {
            "provider": provider.key,
            "provider_disabled": off is not None,
            # None: the published exclusions are missing or stale, so nothing is known.
            "exclusions": None
            if excluded is None
            else ("paid models cooling" if excluded.unverifiable(provider) else "published"),
            "models": [
                {
                    "model": r[0],
                    "track_record": r[1] or None,
                    "source": r[2],
                    "offered": (r[0] in known) if known else None,
                    "disabled": switched.model_off(provider.source, r[0]) is not None,
                    "disabled_reason": _off_reason(switched.model_off(provider.source, r[0])),
                    "excluded": refused(r[0]),
                    "available_after": boundary(r[0]).get("available_after"),
                    "availability_status": boundary(r[0]).get("status"),
                    "availability_basis": boundary(r[0]).get("basis"),
                    "boosted_until": (
                        item.until
                        if (item := boosted.get((provider.source, r[0]))) is not None
                        else None
                    ),
                }
                for r in rows
            ],
        },
    )


def _models_billing(context: Context, provider: runtime.Provider, catalog: Path | None) -> Outcome:
    console = context.console
    try:
        found = billing.pool_membership(provider, catalog)
    except billing.CatalogUnavailableError as exc:
        raise UsageError(str(exc)) from None
    console.heading(f"{provider.name} billing ({found.origin})")
    groups = (("paid credits", found.paid), ("free", found.free), ("unknown price", found.unknown))
    console.table(
        ["Billing", "Models", "Examples"],
        [[label, str(len(models)), ", ".join(models[:3])] for label, models in groups],
    )
    console.line()
    console.note(
        "When the provider says the account is out of credits, a worker stops trying "
        "the paid models for the rest of that run. Free and unknown-price models stay eligible."
    )
    return Outcome(Result.COMPLETED, EXIT_OK, found.to_dict())


def add_parser(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    fleet = commands.add_parser(
        "models",
        help=_shared.MODELS_HELP.splitlines()[0],
        description=_shared.MODELS_HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    fleet.add_argument("words", nargs="*", metavar="PROVIDER | disable|enable PROVIDER MODEL")
    fleet.add_argument("--reason", default="", help="why it is turned off (shown in listings)")
    _shared.add_model_arguments(fleet)
    _common(fleet)


COMMANDS = (
    Command("models", cmd_models),
)
