"""``baste re-age``: make an old pull request current, as one commit, first in line."""

from __future__ import annotations

import argparse

from rotisserie.factory_console.commands._shared import EXIT_OK, Command, Outcome, _common
from rotisserie.factory_console.context import Context, UsageError
from rotisserie.factory_console.service import re_age
from rotisserie.factory_console.tracker import Result
from rotisserie.factory_console.verdicts import EXIT_CODES

HELP = """\
Make an old pull request current: one commit on main, at the front of the queue.

  baste re-age 123             re-age one pull request
  baste re-age 123 456         several, in this order
  baste re-age 123 --dry-run   preview the plan, change nothing
  baste re-age --stale         every pull request past the age limit

The change moves to a new pull request with the same title, description, credits
and open review findings. The new pull request also keeps the original creation
date and the count of re-age operations. The old pull request closes with a link
and keeps its branch. The new one needs a new review and new checks.

A pull request that is approved, held, on hold, a draft, from a fork, marked
manual-only or kept by a dependency bot is left alone. If it conflicts with
main, no code changes: it moves to the front of the queue for repair.

The age limit follows how long this repository's pull requests normally take.
"""


def add_parser(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = commands.add_parser(
        "re-age",
        help="make an old PR current: one commit on main, first in the queue",
        description=HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("pulls", nargs="*", metavar="PR", help="pull request numbers")
    parser.add_argument("--stale", action="store_true", help="every one past the age limit")
    parser.add_argument("--dry-run", action="store_true", help="show the plan, change nothing")
    _common(parser)


def _numbers(values: list[str]) -> list[int]:
    found = []
    for value in values:
        text = value.removeprefix("pr:")
        if not text.isdecimal() or int(text) < 1:
            raise UsageError(f"pull requests are numbers: {value!r} is not one")
        found.append(int(text))
    return list(dict.fromkeys(found))


def cmd_re_age(context: Context, arguments: argparse.Namespace) -> Outcome:
    numbers = _numbers(arguments.pulls)
    console = context.console
    if arguments.stale == bool(numbers):
        raise UsageError("Name pull requests, or use --stale for every old one.")
    if arguments.stale:
        try:
            numbers = re_age.stale(context.github.repo)
        except (RuntimeError, OSError, ValueError) as exc:
            raise UsageError(f"The age check failed, so nothing was re-aged: {exc}") from None
        if not numbers:
            console.ok("No pull request is past the age limit.")
            return Outcome(Result.COMPLETED, EXIT_OK, {"dry_run": arguments.dry_run, "results": []})
    try:
        outcomes = re_age.run(
            context.github, numbers, holder="console-re-age", dry_run=arguments.dry_run
        )
    except RuntimeError as exc:
        raise UsageError(f"Claims could not be checked, so nothing was re-aged: {exc}") from None
    for outcome in outcomes:
        show = console.fail if not outcome.ok else console.ok
        if outcome.status in ("skipped", "conflicts"):
            show = console.warn
        show(outcome.text)
    if arguments.dry_run:
        console.note("Dry run: nothing changed.")
    failed = any(not outcome.ok for outcome in outcomes)
    return Outcome(
        Result.FAILED if failed else Result.COMPLETED,
        EXIT_CODES[Result.FAILED] if failed else EXIT_OK,
        {"dry_run": arguments.dry_run, "results": [outcome.to_dict() for outcome in outcomes]},
    )


COMMANDS = (Command("re-age", cmd_re_age),)
CLI_ONLY = {
    "re-age": (
        "moves a pull request to a new one and closes the old one under a store lease, "
        "which the hosted control room cannot take; the scheduled stale check already "
        "does it without an operator"
    ),
}
