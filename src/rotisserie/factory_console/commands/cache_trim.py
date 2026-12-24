from __future__ import annotations

import argparse
import time
from pathlib import Path

from rotisserie.factory_console.commands._shared import EXIT_OK, Command, Outcome
from rotisserie.factory_console.context import Context, UsageError
from rotisserie.factory_console.service import cache_trim
from rotisserie.factory_console.tracker import EXIT_CODES, Result

HELP = """\
Trim shared CARGO_TARGET_DIR caches by age. Show the plan by default. Use --apply to delete.

  baste cache-trim --config /path/disk.toml
  baste cache-trim --config /path/disk.toml --apply

The command reads target_roots and idle_hours from the [disk] table.
The plan includes incremental/ and examples/ in each cargo profile directory within the roots.
The plan also includes deps/ artifacts with no reads or writes for idle_hours.
The command skips and reports caches that a running cargo or rustc process uses.
If the command cannot read the target directory of a running cargo or rustc process,
it skips and reports every cache.
The command deletes nothing outside the roots.
"""


def add_parser(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = commands.add_parser(
        "cache-trim",
        help=HELP.splitlines()[0],
        description=HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--config", type=Path, required=True, help="TOML file with a [disk] table")
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Delete the planned files and directories. The default shows the plan only.",
    )
    parser.add_argument("--repo", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    for flag in ("--json", "--verbose"):
        parser.add_argument(
            flag, action="store_true", default=argparse.SUPPRESS, help=argparse.SUPPRESS
        )


def cmd_cache_trim(context: Context, arguments: argparse.Namespace) -> Outcome:
    try:
        settings = cache_trim.load_settings(arguments.config)
    except cache_trim.CacheTrimConfigError as exc:
        raise UsageError(str(exc)) from exc
    trimmer = cache_trim.Trimmer(settings, cache_trim.ProcBuilds(), time.time)
    plan = trimmer.plan()
    console = context.console
    data: dict[str, object] = {"plan": plan.to_dict(), "applied": arguments.apply}
    console.heading(f"Shared cache trim: {'applying' if arguments.apply else 'plan'}")
    for skip in plan.skipped:
        console.warn(f"Skipped {skip.cache}", skip.reason)
    rows = [[item.kind, item.path, cache_trim_size(item.size)] for item in plan.candidates]
    if rows:
        console.table(["Kind", "Path", "Frees"], rows)
    if not arguments.apply:
        console.line(f"  {cache_trim_size(plan.total)} reclaimable; rerun with --apply to delete")
        return Outcome(Result.COMPLETED, EXIT_OK, data)
    results = trimmer.trim(plan)
    data["results"] = [result.to_dict() for result in results]
    data["reclaimed"] = cache_trim.reclaimed(results)
    failed = [result for result in results if not result.ok]
    for result in failed:
        console.warn(f"Not removed {result.path}", result.text)
    console.line(f"  reclaimed {cache_trim_size(cache_trim.reclaimed(results))}")
    if any(result.text.startswith("partly") for result in failed):
        return Outcome(Result.FAILED, EXIT_CODES[Result.FAILED], data)
    return Outcome(Result.COMPLETED, EXIT_OK, data)


def cache_trim_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "K", "M", "G", "T"):
        if value < 1024 or unit == "T":
            return f"{value:.0f}{unit}" if unit == "B" else f"{value:.1f}{unit}"
        value /= 1024
    raise AssertionError("unreachable")


COMMANDS = (Command("cache-trim", cmd_cache_trim),)
