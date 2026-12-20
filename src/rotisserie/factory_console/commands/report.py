from __future__ import annotations

import argparse
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, timedelta

from rotisserie.factory_console import runtime
from rotisserie.factory_console.commands._shared import (
    EXIT_OK,
    OUTCOME_WORDS,
    STATS_BRANCH,
    Outcome,
)
from rotisserie.factory_console.commands.settings import _health_word
from rotisserie.factory_console.commands.status import parse_since
from rotisserie.factory_console.context import Context
from rotisserie.factory_console.github import (
    GitHub,
    GitHubError,
    Obj,
    integer,
    items,
    obj,
    string,
    timestamp,
)
from rotisserie.factory_console.service import (
    efficiency,
    live_health,
    public_dashboard,
    reliability,
)
from rotisserie.factory_console.service import report as shared
from rotisserie.factory_console.service.failures import runs_since
from rotisserie.factory_console.service.public_dashboard import Dashboard
from rotisserie.factory_console.tracker import (
    DISPATCH_WORKFLOW,
    EXIT_CODES,
    WORKER_WORKFLOW,
    Result,
    Tracker,
)
from rotisserie.factory_console.ui import Console, duration, local_time, since
from rotisserie.factory_console.work import current_work, one_per_worker


def cmd_report(context: Context, arguments: argparse.Namespace) -> Outcome:
    console = context.console
    github = context.github
    now = context.clock.now()
    start = parse_since(arguments.since, now)
    iso = start.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    console.heading(
        f"Factory report since {local_time(start)} ({duration((now - start).total_seconds())} ago)"
    )
    data: dict[str, object] = {"since": start.isoformat()}

    # Is it running at all?
    dispatches = items(
        github.repo_api(f"actions/workflows/{DISPATCH_WORKFLOW}/runs?per_page=1"), "workflow_runs"
    )
    last_dispatch = timestamp(dispatches[0], "created_at") if dispatches else None
    workers = runs_since(github, WORKER_WORKFLOW, iso)
    coding_now = one_per_worker(current_work(github, with_session=False))
    console.line(console.bold("Is it running?"))
    if last_dispatch is None or now - last_dispatch > timedelta(minutes=20):
        console.fail(
            "The scheduler has not run recently", f"last run {since(last_dispatch, now)} ago"
        )
    else:
        console.ok("Scheduler is running", f"last run {since(last_dispatch, now)} ago")
    console.note(f"{len(coding_now)} item(s) being worked on now  (details: baste status)")
    data["scheduler_last_run"] = last_dispatch.isoformat() if last_dispatch else None
    data["working_now"] = len(coding_now)

    # What shipped?
    merged = _search(github, f"repo:{context.repo} is:pr is:merged merged:>={iso}")
    opened = _search(github, f"repo:{context.repo} is:pr created:>={iso}")
    console.line()
    console.line(console.bold(f"Merged ({len(merged)})"))
    for pr in merged[:25]:
        console.line(
            f"  {console.green(console.ok_mark)} #{integer(pr, 'number')}  "
            f"{string(pr, 'title')[:80]}"
        )
    if not merged:
        console.line("  Nothing merged.")
    open_now = [pr for pr in opened if string(pr, "state") == "open"]
    console.note(f"{len(opened)} pull request(s) opened; {len(open_now)} still open")
    data["merged"] = [
        {"number": integer(pr, "number"), "title": string(pr, "title")} for pr in merged
    ]
    data["opened"] = len(opened)

    # How did the workers do?
    conclusions = Counter(string(run, "conclusion") or string(run, "status") for run in workers)
    console.line()
    console.line(console.bold(f"Workers ({len(workers)} runs)"))
    console.note(
        ", ".join(f"{count} {_conclusion_word(name)}" for name, count in conclusions.most_common())
        or "No worker runs."
    )
    data["worker_runs"] = dict(conclusions)

    # What is broken?
    failed = [run for run in workers if string(run, "conclusion") == "failure"][:15]
    capacity, problems = split_capacity(_failure_reasons(github, failed))
    console.line()
    console.line(console.bold("Where it is breaking"))
    if failed:
        console.note(f"from the {len(failed)} most recent failed worker runs")
    for (reason, provider), count in capacity.most_common(5):
        console.line(
            f"  {console.yellow(console.warn_mark)} {count}×  {reason}"
            + (f"  {console.dim('(' + provider + ')')}" if provider else "")
        )
    data["no_capacity"] = [
        {"reason": reason, "provider": provider, "count": count}
        for (reason, provider), count in capacity.most_common(20)
    ]
    if problems:
        for (reason, provider), count in problems.most_common(8):
            console.line(
                f"  {console.red(console.fail_mark)} {count}×  {reason}"
                + (f"  {console.dim('(' + provider + ')')}" if provider else "")
            )
    else:
        console.line("  No worker failures with a recorded reason.")
    data["failures"] = [
        {"reason": reason, "provider": provider, "count": count}
        for (reason, provider), count in problems.most_common(20)
    ]
    main_state = _main_health(github)
    if main_state:
        console.fail(f"main has failing checks: {', '.join(main_state[:5])}")
    else:
        console.ok("main is green")
    data["main_failing_checks"] = main_state
    stats = _load_stats(github)
    if stats is not None:
        rows = _provider_rows(stats, "24h")
        bad = [row for row in rows if row[2] == "0" and int(row[1]) >= 3]
        for row in bad:
            console.warn(f"{row[0]}: {row[1]} runs in 24h, none delivered")
    # Explorer freshness is a daily text report read only. Overview and web
    # loads run report as a --json panel sharing reads across panels, so a
    # --json report must never fetch the Pages snapshot.
    if not console.json_mode:
        dashboard = public_dashboard.load(github, context.repo, now)
        _show_dashboard(console, dashboard)
        data["public_dashboard"] = dashboard.to_dict()
    return Outcome(Result.COMPLETED, EXIT_OK, data)


def _show_dashboard(console: Console, dashboard: Dashboard) -> None:
    """Link the public explorer and state how old its published data is."""
    console.line()
    console.line(console.bold("Public dashboard"))
    if dashboard.status == "unavailable":
        console.warn(f"{dashboard.url} - published data unavailable")
        return
    age = duration(dashboard.age_seconds or 0)
    if dashboard.status == "stale":
        console.warn(f"{dashboard.url} - data is stale: last published {age} ago")
    else:
        console.ok(f"{dashboard.url} - data published {age} ago")


def _conclusion_word(name: str) -> str:
    return {
        "success": "finished",
        "failure": "failed",
        "cancelled": "stopped",
        "in_progress": "running",
        "queued": "waiting",
        "skipped": "skipped",
    }.get(name, name)


def _failure_reasons(github: GitHub, runs: list[Obj]) -> Counter[tuple[str, str]]:
    tracker = Tracker(github)

    def reasons(run: Obj) -> list[tuple[str, str]]:
        run_id = integer(run, "id")
        if run_id is None:
            return []
        title = re.match(r"^Factory (\d+) ", string(run, "display_title"))
        provider = runtime.provider_for_worker(title.group(1)) if title else None
        try:
            outcome = tracker.worker_outcome(tracker.jobs(run_id))
        except GitHubError:
            return []
        return [(plain_failure(outcome.message), provider.name if provider else "")]

    counter: Counter[tuple[str, str]] = Counter()
    with ThreadPoolExecutor(max_workers=6) as pool:
        for found in pool.map(reasons, runs):
            counter.update(found)
    return counter


_search = shared.search
_main_health = shared.main_failing_checks
_provider_rows = shared.provider_rows
split_capacity = shared.split_capacity
plain_failure = shared.plain_failure
_load_stats = reliability.load_stats
_window = reliability.window
_count = reliability.count


def _by_action(kinds: Obj) -> list[tuple[str, int, int]]:
    """Per action: runs that succeeded (a PR for implement, else completed) of all runs."""
    found = []
    for kind, raw in sorted(kinds.items()):
        counts = obj(raw)
        done = _count(counts, "delivered" if kind == "implement" else "completed")
        found.append((kind, done, _count(counts, "runs")))
    return found


def cmd_stats(context: Context, arguments: argparse.Namespace) -> Outcome:
    console = context.console
    stats = _load_stats(context.github)
    if stats is None:
        console.fail("No reliability snapshot has been published yet")
        console.line(
            "  The dashboard job publishes factory-stats.json to the "
            f"{STATS_BRANCH} branch every 15 minutes."
        )
        return Outcome(Result.UNKNOWN, EXIT_CODES[Result.UNKNOWN], {})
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
