from __future__ import annotations

import argparse
from collections import Counter

from rotisserie.factory_console import runtime
from rotisserie.factory_console.commands import _shared
from rotisserie.factory_console.commands._shared import Command, EXIT_OK, Outcome, _common
from rotisserie.factory_console.commands.fleet import _reason, _report, _switch_words
from rotisserie.factory_console.commands.stats import _count, _load_stats, _provider_rows, _window
from rotisserie.factory_console.context import Context, UsageError
from rotisserie.factory_console.github import Obj, items, string
from rotisserie.factory_console.service import fleet, providers
from rotisserie.factory_console.tracker import EXIT_CODES, Result
from rotisserie.factory_console.work import current_work

AUDIT_MIN_RUNS = 10


def cmd_providers(context: Context, arguments: argparse.Namespace) -> Outcome:
    usage = "baste providers [disable|enable NAME | audit] [--reason TEXT]"
    if arguments.change[:1] == ["audit"]:
        return _audit(context, arguments, arguments.change[1:])
    switch = _switch_words(arguments.change, 2, usage)
    if switch is not None:
        enabled, (name,) = switch
        try:
            change = fleet.set_provider(
                context.github,
                name,
                enabled=enabled,
                reason=arguments.reason,
                now=context.clock.now(),
            )
        except fleet.SwitchError as exc:
            raise UsageError(str(exc)) from None
        return _report(context, change, f"Provider {fleet.display_name(change.provider)}")
    if arguments.change:
        raise UsageError(f"Usage: {usage}")
    console = context.console
    working = Counter(item.provider for item in current_work(context.github, with_session=False))
    stats = _load_stats(context.github)
    delivered: dict[str, str] = {}
    if stats is not None:
        for row in _provider_rows(stats, "7d"):
            delivered[row[0]] = f"{row[2]} PRs / {row[1]} runs"
    variables = providers.repository_variables(context.github)
    switched = fleet.state(variables)
    rows = []
    out = []
    for setup in providers.provider_setup(context.github, variables):
        provider = setup.provider
        ready = (
            "unknown"
            if not setup.known
            else ("ready" if not setup.missing else "missing " + ", ".join(setup.missing))
        )
        off = switched.provider_off(provider.source)
        rows.append(
            [
                provider.key,
                provider.name,
                ready,
                _reason(off) or "on",
                str(working.get(provider.name, 0)),
                delivered.get(provider.name, ""),
            ]
        )
        out.append(
            {
                "provider": provider.key,
                "name": provider.name,
                "setup": ready,
                "disabled": off is not None,
                "disabled_reason": off.reason if off else None,
                "working_now": working.get(provider.name, 0),
                "model_prefix": provider.model_prefix or None,
                "model_prefixes": list(provider.prefixes) or None,
            }
        )
    for name, title in sorted(fleet.extra_lanes().items()):
        off = switched.provider_off(name)
        rows.append([name, title, "outside the worker fleet", _reason(off) or "on", "", ""])
        out.append(
            {
                "provider": name,
                "name": title,
                "setup": "outside the worker fleet",
                "disabled": off is not None,
                "disabled_reason": off.reason if off else None,
                "working_now": None,
                "model_prefix": None,
                "model_prefixes": None,
            }
        )
    console.heading("Providers")
    console.table(["Provider", "Name", "Setup", "Switch", "Working", "Last 7 days"], rows)
    console.line()
    console.note(
        "A ready provider still has to prove itself: "
        "the worker checks price, quota and access at start."
    )
    console.note("Turn one off: baste providers disable NAME --reason TEXT")
    console.note("Find every provider that delivered nothing: baste providers audit")
    return Outcome(
        Result.COMPLETED,
        EXIT_OK,
        {"providers": out, "disabled_models": [m.to_dict() for m in switched.models.values()]},
    )


def _zero_delivery(stats: Obj, window: str, min_runs: int) -> list[tuple[runtime.Provider, int]]:
    """Providers with enough runs and no delivered PR in the window, most wasted first."""
    known = {provider.source: provider for provider in runtime.providers()}
    found: list[tuple[runtime.Provider, int]] = []
    for entry in items(stats, "providers"):
        counts = _window(entry, window)
        runs = _count(counts, "runs")
        if runs < min_runs or _count(counts, "delivered") > 0:
            continue
        provider = known.get(string(entry, "source"))
        if provider is not None:
            found.append((provider, runs))
    return sorted(found, key=lambda row: (-row[1], row[0].key))


def _audit(context: Context, arguments: argparse.Namespace, words: list[str]) -> Outcome:
    console = context.console
    if words:
        raise UsageError(
            "Usage: baste providers audit "
            "[--window 24h|7d] [--min-runs N] [--apply] [--reason TEXT]"
        )
    if arguments.min_runs < 1:
        raise UsageError("--min-runs must be at least 1")
    stats = _load_stats(context.github)
    if stats is None:
        console.fail("No reliability snapshot has been published yet")
        console.line("  The dashboard job publishes it every 15 minutes.")
        return Outcome(Result.UNKNOWN, EXIT_CODES[Result.UNKNOWN], {})
    window, min_runs = arguments.window, arguments.min_runs
    switched = fleet.read(context.github)
    found = _zero_delivery(stats, window, min_runs)
    candidates = [
        (provider, runs)
        for provider, runs in found
        if switched.provider_off(provider.source) is None
    ]
    already_off = len(found) - len(candidates)
    console.heading(f"No-delivery providers ({window}, at least {min_runs} runs)")
    if not candidates:
        console.ok("Every provider that ran delivered at least one PR")
        if already_off:
            console.note(f"{already_off} no-delivery provider(s) are already turned off")
        return Outcome(
            Result.COMPLETED,
            EXIT_OK,
            {
                "window": window,
                "min_runs": min_runs,
                "wasted_runs": 0,
                "providers": [],
                "applied": [],
            },
        )
    console.table(
        ["Provider", "Name", "Runs", "Delivered"],
        [[provider.key, provider.name, str(runs), "0"] for provider, runs in candidates],
    )
    wasted = sum(runs for _, runs in candidates)
    console.warn(
        f"{len(candidates)} provider(s) burned {wasted} runs in {window} "
        "without delivering a single PR"
    )
    if already_off:
        console.note(f"{already_off} further no-delivery provider(s) are already turned off")
    reason = arguments.reason or f"0 delivered PRs in {window}; baste providers audit"
    applied: list[str] = []
    if arguments.apply:
        for provider, _runs in candidates:
            fleet.set_provider(
                context.github,
                provider.key,
                enabled=False,
                reason=reason,
                now=context.clock.now(),
            )
            applied.append(provider.key)
        console.ok(f"Turned off {len(applied)} provider(s)", reason)
        console.note("Running work continues; stop it: baste cancel issue:N (or pr:N)")
    else:
        console.line()
        console.note(
            "A cold provider is still eligible for work; a hot free offer can appear at any time."
        )
        console.note("Turn one off: baste providers disable NAME --reason TEXT")
        console.note("Apply all of them: baste providers audit --apply --reason TEXT")
    return Outcome(
        Result.COMPLETED,
        EXIT_OK,
        {
            "window": window,
            "min_runs": min_runs,
            "wasted_runs": wasted,
            "providers": [
                {
                    "provider": provider.key,
                    "name": provider.name,
                    "source": provider.source,
                    "runs": runs,
                    "delivered": 0,
                    "disabled": False,
                }
                for provider, runs in candidates
            ],
            "already_disabled": already_off,
            "applied": applied,
            "applied_reason": reason if applied else None,
        },
    )


def add_parser(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    fleet = commands.add_parser(
        "providers",
        help=_shared.PROVIDERS_HELP.splitlines()[0],
        description=_shared.PROVIDERS_HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    fleet.add_argument("change", nargs="*", metavar="[disable|enable NAME]")
    fleet.add_argument("--reason", default="", help="why it is turned off (shown in listings)")
    _shared.add_provider_audit_arguments(fleet)
    _common(fleet)


COMMANDS = (
    Command("providers", cmd_providers),
)
