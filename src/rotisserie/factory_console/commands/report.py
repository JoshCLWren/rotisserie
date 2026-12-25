from __future__ import annotations

import argparse
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, timedelta

from rotisserie.factory_console import runtime
from rotisserie.factory_console.commands._shared import EXIT_OK, Command, Outcome, _common
from rotisserie.factory_console.commands.status import parse_since
from rotisserie.factory_console.context import Context
from rotisserie.factory_console.github import (
    GitHub,
    GitHubError,
    Obj,
    integer,
    items,
    string,
    timestamp,
)
from rotisserie.factory_console.service import public_dashboard, reliability
from rotisserie.factory_console.service import report as shared
from rotisserie.factory_console.service.failures import runs_since
from rotisserie.factory_console.service.public_dashboard import Dashboard
from rotisserie.factory_console.tracker import DISPATCH_WORKFLOW, WORKER_WORKFLOW, Result, Tracker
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


def add_parser(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    report = commands.add_parser("report", help="what happened since you last looked")
    report.add_argument(
        "--since", default="12h", help="how far back: 12h, 2d, or a date (default 12h)"
    )
    _common(report)


COMMANDS = (Command("report", cmd_report),)
CONTROLS = {
    "report": ("read:report",),
}
