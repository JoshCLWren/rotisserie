from __future__ import annotations

import argparse

from rotisserie.factory_console.commands._shared import Command, Outcome, _split_target
from rotisserie.factory_console.context import Context, UsageError
from rotisserie.factory_console.tracker import EXIT_CODES, Result

HELP = """\
This retired command cannot permit a contributor to review their pull request.

  baste allow-self-review pr:N  Report that the command makes no changes.

Known contributors may not review their PR. Neither a person nor an
automatic grant can remove this exclusion. The command does not change
GitHub. Choose a different reviewer.
"""


def add_parser(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = commands.add_parser(
        "allow-self-review",
        help=HELP.splitlines()[0],
        description=HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("what", help="pr:N")
    parser.add_argument(
        "--yes", "-y", action="store_true", help="accepted for compatibility. No changes are made"
    )
    parser.add_argument("--repo", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    for flag in ("--json", "--verbose"):
        parser.add_argument(
            flag, action="store_true", default=argparse.SUPPRESS, help=argparse.SUPPRESS
        )


def cmd_allow_self_review(context: Context, arguments: argparse.Namespace) -> Outcome:
    kind, number = _split_target(arguments.what)
    if kind != "pr":
        raise UsageError("allow-self-review takes a pull request: pr:N")
    context.console.fail(
        f"PR #{number}: Known contributors may not review their PR. "
        "Choose a different reviewer; nothing was changed."
    )
    return Outcome(Result.FAILED, EXIT_CODES[Result.FAILED], {"pr": number})


COMMANDS = (Command("allow-self-review", cmd_allow_self_review),)
