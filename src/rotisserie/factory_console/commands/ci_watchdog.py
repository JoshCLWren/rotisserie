from __future__ import annotations

import argparse

from rotisserie.factory_console.commands._shared import EXIT_OK, Command, Outcome, _common
from rotisserie.factory_console.context import Context, UsageError
from rotisserie.factory_console.service import ci_watchdog
from rotisserie.factory_console.tracker import EXIT_CODES, Result
from rotisserie.factory_console.ui import Console, duration

READ_TIMEOUT = 30.0

HELP = """\
Detect reviewed PRs with absent, canceled, failed, or stalled CI Summary checks.

  baste ci-watchdog                       Show problems (read-only).
  baste ci-watchdog --retrigger           Dispatch ci.yml for absent or canceled checks.
  baste ci-watchdog --stalled-minutes 45  Treat pending CI Summary older than 45m as stalled.
  baste ci-watchdog --ghost-minutes 60    List queued workflow_dispatch CI runs older than 60m.

Select open PRs in the review stage (`factory:review`).
Exclude drafts and PRs with `factory:building` or `factory:changes-requested`.
The explicit retrigger option dispatches only ci.yml on a same-repository PR branch.
It dispatches only for absent or canceled CI Summary runs.
It never dispatches fork workflows, bypasses required checks, or closes PRs.
"""


def add_parser(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = commands.add_parser(
        "ci-watchdog",
        help="find reviewed PRs with absent, canceled, failed, or stalled CI Summary checks",
        description=HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--retrigger",
        action="store_true",
        help="dispatch ci.yml for absent or canceled CI Summary checks (safe, explicit)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="with --retrigger, show the dispatch plan without a dispatch",
    )
    parser.add_argument(
        "--stalled-minutes",
        type=int,
        default=ci_watchdog.DEFAULT_STALLED_MINUTES,
        help=(
            f"pending CI Summary age treated as stalled "
            f"(default {ci_watchdog.DEFAULT_STALLED_MINUTES})"
        ),
    )
    parser.add_argument(
        "--ghost-minutes",
        type=int,
        default=ci_watchdog.DEFAULT_GHOST_MINUTES,
        help=(
            f"age of a queued CI run from workflow_dispatch "
            f"(default {ci_watchdog.DEFAULT_GHOST_MINUTES})"
        ),
    )
    _common(parser)


def cmd_ci_watchdog(context: Context, arguments: argparse.Namespace) -> Outcome:
    if arguments.stalled_minutes < 0:
        raise UsageError("--stalled-minutes must be 0 or more.")
    if arguments.ghost_minutes < 0:
        raise UsageError("--ghost-minutes must be 0 or more.")
    console = context.console
    github = context.github
    now = context.clock.now()
    saved = github.timeout
    github.timeout = min(saved, READ_TIMEOUT)
    try:
        console.waiting("Scanning reviewed PRs for CI Summary problems")
        report = ci_watchdog.scan_reviewed_pr_ci(
            github,
            now=now,
            stalled_minutes=int(arguments.stalled_minutes),
            ghost_minutes=int(arguments.ghost_minutes),
        )
    finally:
        github.timeout = saved
        console.finish()

    actions: list[ci_watchdog.RetriggerAction] = []
    if arguments.retrigger and report.retriggerable:
        console.waiting("Dispatching CI for missing/cancelled heads")
        try:
            actions = ci_watchdog.retrigger_ci(
                github,
                report.retriggerable,
                workflow=ci_watchdog.CI_WORKFLOW,
                dry_run=bool(arguments.dry_run),
            )
        finally:
            console.finish()

    data = report.to_dict()
    data["actions"] = [action.to_dict() for action in actions]
    data["dry_run"] = bool(arguments.dry_run)
    _show(
        console,
        report,
        actions,
        retrigger=bool(arguments.retrigger),
        dry_run=bool(arguments.dry_run),
    )

    if arguments.retrigger and actions and any(not action.ok for action in actions):
        return Outcome(Result.FAILED, EXIT_CODES[Result.FAILED], data)
    if report.prs or report.ghost_runs:
        # Problems found: completed scan, but signal attention needed.
        return Outcome(Result.COMPLETED, EXIT_OK, data)
    return Outcome(Result.NO_WORK, EXIT_CODES[Result.NO_WORK], data)


def _show(
    console: Console,
    report: ci_watchdog.WatchdogReport,
    actions: list[ci_watchdog.RetriggerAction],
    *,
    retrigger: bool,
    dry_run: bool,
) -> None:
    counts = report.counts()
    console.heading("CI watchdog")
    console.line(
        f"Scanned {counts['scanned_prs']} reviewed/review-ready PR(s); "
        f"{counts['problems']} CI Summary problem(s), {counts['ghost_runs']} ghost queued run(s)."
    )
    if report.prs:
        console.table(
            ["PR", "Problem", "CI Summary", "Age", "Head", "Action"],
            [
                [
                    f"#{row.pr}",
                    row.problem,
                    row.check_conclusion or row.check_status or "missing",
                    duration(row.age_seconds) if row.age_seconds is not None else "-",
                    row.head_short,
                    row.action,
                ]
                for row in report.prs
            ],
        )
    else:
        console.line("No reviewed PR has a missing/cancelled/failed/stalled CI Summary.")
    if report.ghost_runs:
        console.line()
        console.heading("Ghost queued CI workflow_dispatch runs")
        console.table(
            ["Run", "Workflow", "Age", "Branch", "Head"],
            [
                [
                    str(row.id),
                    row.workflow_file,
                    duration(row.age_seconds),
                    row.branch or "?",
                    row.head_sha[:8],
                ]
                for row in report.ghost_runs
            ],
        )
    for action in actions:
        (console.ok if action.ok else console.fail)(action.text)
    if retrigger and not actions and report.retriggerable:
        console.note("No retrigger action taken.")
    elif retrigger and not report.retriggerable:
        console.note("No missing/cancelled CI Summary heads to retrigger.")
    elif not retrigger and report.retriggerable:
        console.note(
            f"{counts['retriggerable']} PR(s) are retriggerable (missing/cancelled). "
            "Re-run with --retrigger to dispatch ci.yml for them."
        )
    if dry_run:
        console.note("Dry run: no workflow was dispatched.")


COMMANDS = (Command("ci-watchdog", cmd_ci_watchdog),)
