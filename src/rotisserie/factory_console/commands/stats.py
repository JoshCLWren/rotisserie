from __future__ import annotations

import argparse

from rotisserie.factory_console import runtime
from rotisserie.factory_console.commands._shared import (
    EXIT_OK,
    OUTCOME_WORDS,
    STATS_BRANCH,
    Command,
    Outcome,
    _common,
    _via,
)
from rotisserie.factory_console.commands.settings import _health_word
from rotisserie.factory_console.context import Context
from rotisserie.factory_console.github import Obj, items, obj, string, timestamp
from rotisserie.factory_console.service import efficiency, live_health, reliability
from rotisserie.factory_console.service import report as shared
from rotisserie.factory_console.tracker import EXIT_CODES, Result
from rotisserie.factory_console.ui import Console, since

_provider_rows = shared.provider_rows
_load_stats = reliability.load_stats
_window = reliability.window
_count = reliability.count


def _published_stats(context: Context) -> tuple[Obj | None, Outcome | None]:
    """The published snapshot, or a truthful failure for missing or unreadable."""
    console = context.console
    found = reliability.read_stats(context.github)
    stats = found.stats
    if stats is not None:
        generated = timestamp(stats, "generated_at")
        if generated is None:
            console.warn("The reliability snapshot is stale: factory-stats.json has no time on it")
            console.line("  The dashboard job publishes it every 15 minutes.")
        elif context.clock.now() - generated > reliability.STATS_STALE_AFTER:
            console.warn(
                "The reliability snapshot is stale: factory-stats.json was generated "
                f"{since(generated, context.clock.now())} ago"
            )
            console.line("  The dashboard job publishes it every 15 minutes.")
        return stats, None
    if found.reason == "unreadable":
        console.fail("The published reliability snapshot is unreadable")
        detail = f" ({found.detail})" if found.detail else ""
        console.line(
            "  factory-stats.json exists on the "
            f"{STATS_BRANCH} branch, but it could not be read{detail}."
        )
    else:
        console.fail("No reliability snapshot has been published yet")
        console.line(
            "  The dashboard job publishes factory-stats.json to the "
            f"{STATS_BRANCH} branch every 15 minutes."
        )
    return None, Outcome(Result.UNKNOWN, EXIT_CODES[Result.UNKNOWN], {})


def cmd_stats(context: Context, arguments: argparse.Namespace) -> Outcome:
    console = context.console
    stats, failure = _published_stats(context)
    if failure is not None:
        return failure
    assert stats is not None
    generated = timestamp(stats, "generated_at")
    if arguments.via == "github":
        console.waiting("Reading live cooldowns through the label claim workflow on GitHub")
    current = live_health.read_current(context.github, context.clock, via=arguments.via)
    if arguments.via == "github":
        console.finish()
    now = context.clock.now()
    observed = timestamp(current, "generated_at") if current is not None else None
    window = arguments.window
    words = {"24h": "last 24 hours", "7d": "last 7 days"}[window]
    console.heading(f"Reliability, {words}")
    if generated is None:
        console.note("Counts of finished worker runs, with no time on it")
    else:
        console.note(
            f"Counts of finished worker runs, updated {since(generated, context.clock.now())} ago"
        )
    console.line()
    console.line(console.bold("Providers"))
    console.table(
        ["Provider", "Runs", "PRs", "Done", "Idle", "Failed"], _provider_rows(stats, window)
    )
    console.line()
    console.line(console.bold("Models"))
    if observed is not None:
        console.note(f"Current cooldown evidence observed {since(observed, now)} ago")
    elif arguments.via == "github":
        console.note("Current health unavailable; historical counts are not live health.")
    else:
        console.note(
            "Current health not read: live cooldowns need the factory store, or say "
            "'baste stats --via github' to run the label claim workflow. "
            "Historical counts are not live health."
        )
    rows = []
    models = []
    metrics = []
    for entry in items(stats, "models"):
        source = string(entry, "source")
        if arguments.provider and runtime.resolve_provider(arguments.provider).source != source:
            continue
        counts = _window(entry, window)
        runs = _count(counts, "runs")
        health, kept_hot = live_health.model_health(current, source, string(entry, "model"), now)
        status = reliability.health_status(health, now)
        if not runs and status not in ("paused", "retired", "pool limited (eligibility unknown)"):
            continue
        failures = obj(counts.get("failures"))
        top = (
            max(failures.items(), key=lambda pair: pair[1] if isinstance(pair[1], int) else 0)[0]
            if failures
            else ""
        )
        delivered = _count(counts, "delivered")
        by_action = _by_action(obj(counts.get("kinds")))
        throttle, other = _split_failures(failures)
        metrics.append(
            efficiency.ModelMetrics(
                source=source,
                model=string(entry, "model"),
                runs=runs,
                delivered=delivered,
                completed=_count(counts, "completed"),
                failed=_count(counts, "failed"),
                throttle_failures=throttle,
                other_failures=other,
                by_action=tuple(
                    efficiency.ActionMetrics(kind, done, attempts)
                    for kind, done, attempts in by_action
                ),
                health=status,
                kept_hot=kept_hot,
            )
        )
        rows.append(
            [
                string(entry, "model")[:40],
                runtime.provider_for_source(source),
                str(runs),
                str(delivered),
                str(_count(counts, "failed")),
                OUTCOME_WORDS.get(top, top.replace("_", " ")),
                ", ".join(f"{kind} {done}/{runs}" for kind, done, runs in by_action),
                (_health_word(health, now) or "unavailable") + (", kept hot" if kept_hot else ""),
            ]
        )
        models.append(
            {
                "source": source,
                "model": string(entry, "model"),
                "runs": runs,
                "delivered": delivered,
                "failed": _count(counts, "failed"),
                "top_failure": top or None,
                "health": status or None,
                "kept_hot": kept_hot,
                "by_action": [
                    {"action": kind, "succeeded": done, "runs": runs}
                    for kind, done, runs in by_action
                ],
            }
        )
    rows.sort(key=lambda row: (-int(row[3]), int(row[4]), -int(row[2])))
    console.table(
        ["Model", "Provider", "Runs", "PRs", "Failed", "Most common failure", "By action", "Now"],
        rows,
    )
    if not rows:
        console.line("  No model ran in this window.")
    ranking = efficiency.rank_models(metrics, historical=current is None)
    _show_efficiency(console, ranking)
    return Outcome(
        Result.COMPLETED,
        EXIT_OK,
        {
            "window": window,
            "generated_at": generated.isoformat() if generated else None,
            "models": models,
            "health_source": "live" if current is not None else "unavailable",
            "health_observed_at": observed.isoformat() if observed else None,
            "efficiency": _efficiency_json(ranking),
        },
    )


def _by_action(kinds: Obj) -> list[tuple[str, int, int]]:
    """Per action: runs that succeeded (a PR for implement, else completed) of all runs."""
    found = []
    for kind, raw in sorted(kinds.items()):
        counts = obj(raw)
        done = _count(counts, "delivered" if kind == "implement" else "completed")
        found.append((kind, done, _count(counts, "runs")))
    return found


def _split_failures(failures: Obj) -> tuple[int, int]:
    """(throttle/quota failures, other failures) from a snapshot failures dict."""
    throttle = other = 0
    for reason, value in failures.items():
        if not isinstance(value, int):
            continue
        if reason in efficiency.THROTTLE_QUOTA:
            throttle += value
        else:
            other += value
    return throttle, other


def _key_actions(record: efficiency.ModelMetrics) -> str:
    """The action rates that decide the ranks, compactly."""
    names = ("implement", "review", "review-findings")
    found = [action for name in names if (action := record.action(name)) is not None]
    return ", ".join(f"{action.action} {action.succeeded}/{action.attempts}" for action in found)


def _rank_json(rank: efficiency.Rank) -> dict[str, object]:
    return {
        "metric": rank.metric,
        "label": efficiency.RANK_LABELS[rank.metric],
        "source": rank.source,
        "model": rank.model,
        "succeeded": rank.succeeded,
        "attempts": rank.attempts,
        "rate": rank.rate,
    }


def _efficiency_json(ranking: efficiency.Ranking) -> dict[str, object]:
    """The additive ``efficiency`` key; existing stats keys keep their meaning."""
    return {
        "historical": ranking.historical,
        "guards": {
            "workhorse_min_runs": efficiency.WORKHORSE_MIN_RUNS,
            "action_min_attempts": efficiency.ACTION_MIN_ATTEMPTS,
        },
        "headline": {
            metric: (_rank_json(rank) if (rank := ranking.rank(metric)) else None)
            for metric in efficiency.RANK_ORDER
        },
        "models": [
            {
                "source": record.source,
                "model": record.model,
                "runs": record.runs,
                "delivered": record.delivered,
                "completed": record.completed,
                "failed": record.failed,
                "throttle_failures": record.throttle_failures,
                "other_failures": record.other_failures,
                "pr_yield": record.pr_yield,
                "finish_rate": record.finish_rate,
                "throttle_rate": record.throttle_rate,
                "other_failure_rate": record.other_failure_rate,
                "by_action": [
                    {
                        "action": action.action,
                        "succeeded": action.succeeded,
                        "runs": action.attempts,
                    }
                    for action in record.by_action
                ],
                "health": record.health,
                "kept_hot": record.kept_hot,
                "flagged": record.flagged,
            }
            for record in ranking.models
        ],
    }


def _show_efficiency(console: Console, ranking: efficiency.Ranking) -> None:
    """Efficiency ranking after the Models table, labelled historical or live."""
    console.line()
    heading = "Efficiency ranking"
    heading += " (historical - live health not read)" if ranking.historical else " (live health)"
    console.line(console.bold(heading))
    if ranking.ranks:
        for rank in ranking.ranks:
            console.line(
                f"  {efficiency.RANK_LABELS[rank.metric]:<24} "
                f"{rank.source} / {rank.model}  "
                f"{efficiency.rate_text(rank.succeeded, rank.attempts)}"
            )
    else:
        console.line("  No model qualifies for a headline rank.")
    console.note(
        f"Headline ranks need {efficiency.WORKHORSE_MIN_RUNS}+ runs overall, or "
        f"{efficiency.ACTION_MIN_ATTEMPTS}+ attempts of an action; every rate shows "
        "done/attempts."
    )
    rows = []
    for record in ranking.models:
        health = "not read" if ranking.historical else record.health
        if record.flagged:
            health += " - flagged, not ranked"
        rows.append(
            [
                record.model[:40],
                runtime.provider_for_source(record.source),
                str(record.runs),
                efficiency.rate_text(record.delivered, record.runs),
                efficiency.rate_text(record.finished, record.runs),
                efficiency.rate_text(record.throttle_failures, record.runs),
                efficiency.rate_text(record.other_failures, record.runs),
                _key_actions(record),
                health,
            ]
        )
    console.table(
        [
            "Model",
            "Provider",
            "Runs",
            "PR yield",
            "Finish",
            "Throttle/quota",
            "Other failed",
            "Key actions",
            "Health",
        ],
        rows,
    )


def add_parser(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    stats = commands.add_parser("stats", help="which providers and models actually deliver")
    stats.add_argument("--window", choices=("24h", "7d"), default="7d")
    stats.add_argument("--provider", help="only this provider")
    _via(stats)
    _common(stats)


COMMANDS = (Command("stats", cmd_stats),)
