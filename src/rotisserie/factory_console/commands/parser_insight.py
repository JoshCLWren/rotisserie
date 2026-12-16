from __future__ import annotations

import argparse

from rotisserie.factory_console.commands import _shared, ready
from rotisserie.factory_console.service import estimate_neon as neon
from rotisserie.factory_console.service import workflow_runs
from rotisserie.factory_console.service.estimate import DEFAULT_SAMPLE, SAMPLE_RANGE


def add_insight_parsers(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    ready.add_parser(commands)
    controller_runs = commands.add_parser(
        "runs",
        help="workflow runs in this repo since a time; with issue:N/pr:N, that item's "
        "label-claim controller runs",
        description=(
            "With issue:N or pr:N: recent label-claim controller runs for that item, "
            "with their results. With no item: repository-wide workflow runs created "
            "since --since, newest first — status or conclusion, event, branch and "
            "head, and duration for finished runs. This is a list view only; "
            "'checks' says why a run's jobs failed."
        ),
    )
    controller_runs.add_argument(
        "what",
        nargs="?",
        default=None,
        help="issue:N or pr:N for label-claim controller runs; omit for workflow runs",
    )
    controller_runs.add_argument(
        "--since",
        default="24h",
        help="workflow runs: how far back: 24h, 3d, 90m, or a date (default 24h)",
    )
    controller_runs.add_argument(
        "--status",
        choices=workflow_runs.STATUSES,
        help="workflow runs: only this status or conclusion, e.g. failure (default all)",
    )
    controller_runs.add_argument(
        "--workflow",
        metavar="FILE",
        help="workflow runs: only this workflow file or id, e.g. ci.yml (default all)",
    )
    controller_runs.add_argument(
        "--limit",
        type=int,
        default=None,
        help="runs to show (per-item 5; workflow runs 20; max 100)",
    )
    _common(controller_runs)

    stats = commands.add_parser(
        "ci-stats",
        help="CI timing statistics over recent successful runs (read-only)",
        description=(
            "Median and p90 wall time, queue to first job, critical-path execution, "
            "residual ready-gaps and runner-minutes over the newest successful "
            "first-attempt runs of one workflow (50 by default, max 100) — the "
            "numbers behind the 10-minute CI target. --event/--branch narrow the "
            "sample before every figure is computed, so PR-head runs can be "
            "measured separately from push-to-main runs. A per-job breakdown "
            "ranks the longest jobs by median duration. Critical path uses jobs-API "
            "needs edges when present; the API returns none today, so it is the "
            "longest single job. Read-only: runs whose jobs are missing are "
            "excluded from decomposition and counted, never fabricated."
        ),
    )
    stats.add_argument(
        "--workflow",
        default="ci.yml",
        metavar="FILE",
        help="workflow file or id to measure (default ci.yml)",
    )
    stats.add_argument(
        "--limit",
        type=int,
        default=None,
        help="successful first-attempt runs to sample (default 50, max 100)",
    )
    stats.add_argument(
        "--since",
        default=None,
        help="only runs created since: 24h, 3d, 90m, or a date (default all sampled)",
    )
    stats.add_argument(
        "--event",
        action="append",
        default=None,
        metavar="NAME",
        help="only runs of this GitHub event, e.g. pull_request (repeatable; default all events)",
    )
    stats.add_argument(
        "--branch",
        action="append",
        default=None,
        metavar="NAME",
        help="only runs whose head branch is this, e.g. main (repeatable; default all branches)",
    )
    _common(stats)

    timeline = commands.add_parser(
        "history", help="label changes, close/reopen, factory markers and controller runs"
    )
    timeline.add_argument("what", help="issue:N or pr:N")
    timeline.add_argument("--limit", type=int, default=40, help="timeline items (40)")
    _common(timeline)

    guess = commands.add_parser(
        "estimate",
        help="expected attempts, time to merge and unattended chance, from similar past items",
        description=(
            "Compare the item with recent finished factory work in the same category, "
            "intake labels and issue size. Each figure shows a median, the middle 80% and "
            "how many past items it used. With too few similar items it gives no number."
        ),
    )
    guess.add_argument("what", help="issue:N or pr:N")
    guess.add_argument(
        "--sample",
        type=int,
        default=DEFAULT_SAMPLE,
        help=f"recent closed factory PRs to read ({SAMPLE_RANGE[0]} to {SAMPLE_RANGE[1]}, "
        f"default {DEFAULT_SAMPLE})",
    )
    guess.add_argument(
        "--via",
        choices=("direct", "github"),
        default="direct",
        help="direct: count attempts from GitHub markers (default); github: run the label "
        "claim workflow to read exact attempts from store history, falling back to GitHub",
    )
    guess.add_argument(
        "--no-wait", action="store_true", help="with --via github, start the run and return"
    )
    guess.add_argument(
        "--run", type=int, help="use the store history an earlier --via github run published"
    )
    _common(guess)

    failed = commands.add_parser(
        "failures",
        help="failed worker runs grouped by job and step, with error, class and run links",
    )
    failed.add_argument(
        "what",
        nargs="?",
        help="only this item: pr:N, issue:N, or a bare N (matches either)",
    )
    failed.add_argument(
        "--since", default="10h", help="how far back: 10h, 2d, or a date (default 10h)"
    )
    failed.add_argument("--limit", type=int, default=60, help="newest failed runs to read (60)")
    _common(failed)

    trusted = commands.add_parser(
        "estimate-history",
        help="publish bounded per-item store history for estimates (trusted Actions only)",
    )
    low, high = neon.DAYS_RANGE
    trusted.add_argument(
        "--days", type=int, default=neon.DEFAULT_DAYS, help=f"days to read ({low} to {high})"
    )
    low, high = neon.ROWS_RANGE
    trusted.add_argument(
        "--rows", type=int, default=neon.DEFAULT_ROWS, help=f"row cap ({low} to {high})"
    )
    _common(trusted)

    clash = commands.add_parser(
        "conflicts", help="which of a pull request's files main also changed, and where"
    )
    clash.add_argument("what", help="pr:N")
    _common(clash)

    red = commands.add_parser("checks", help="why checks fail on a PR or branch, one line each")
    red.add_argument("what", help="pr:N, main or branch:NAME")
    _common(red)

    choose = commands.add_parser("use", help="show or save the default factory repository")
    choose.add_argument("repository", nargs="?", help="owner/name to save as the default")
    _common(choose)

    from rotisserie.factory_console.commands import burndown

    burndown.add_parser(commands)


def _via(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--via",
        choices=("direct", "github"),
        default="direct",
        help=_shared.VIA_HELP,
    )


def _common(parser: argparse.ArgumentParser) -> None:
    # Accept global flags after the subcommand too (e.g. 'run ... --json').
    parser.add_argument("--repo", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    parser.add_argument(
        "--json", action="store_true", default=argparse.SUPPRESS, help=argparse.SUPPRESS
    )
    parser.add_argument(
        "--verbose", action="store_true", default=argparse.SUPPRESS, help=argparse.SUPPRESS
    )
