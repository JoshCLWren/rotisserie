from __future__ import annotations

import argparse
import os
from datetime import UTC, datetime

from rotisserie.factory_console.commands._shared import EXIT_OK, Command, Outcome, _common
from rotisserie.factory_console.context import Context, UsageError
from rotisserie.factory_console.service import answer
from rotisserie.factory_console.tracker import Result

HELP = """\
Answer claim commands (/claim, /release, /status, /next, /help) from this computer.

  baste answer                  answer every waiting command of your own account once

The Actions job answers the same commands, but it can wait many minutes for a
runner. Run this from a timer for answers in seconds. Whoever answers first marks
the comment with the eyes reaction, and the other one skips it. Commands by other
accounts stay with Actions. Your own /release frees the claim immediately; only
the trusted Actions job verifies completed PR evidence and hands it off.
"""


def add_parser(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = commands.add_parser(
        "answer",
        help="answer waiting claim commands from this computer",
        description=HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    _common(parser)


def cmd_answer(context: Context, arguments: argparse.Namespace) -> Outcome:
    if os.environ.get("GITHUB_ACTIONS") == "true":
        raise UsageError("baste answer runs outside Actions; the label-claim job answers there")
    results = answer.answer(context.github, now=datetime.now(UTC))
    for row in results:
        text = " ".join(str(row.get(key, "")) for key in ("event", "status", "reason"))
        context.console.line(f"#{row['number']}: {text.strip()}")
    if not results:
        context.console.line("No command is waiting.")
    failed = any(row.get("status") == "failed" for row in results)
    data: dict[str, object] = {"answered": results}
    return Outcome(Result.FAILED if failed else Result.COMPLETED, 1 if failed else EXIT_OK, data)


COMMANDS = (Command("answer", cmd_answer),)
