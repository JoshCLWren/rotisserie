"""Read-only preview for explicit epic synchronization."""

from __future__ import annotations

import argparse

from rotisserie.factory_console.commands._shared import (
    EXIT_OK,
    Command,
    Outcome,
    _common,
    _split_target,
)
from rotisserie.factory_console.context import Context, UsageError
from rotisserie.factory_console.service import epic_preview
from rotisserie.factory_console.tracker import Result


def add_parser(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = commands.add_parser("epic", help="preview an epic's child task list and missing links")
    parser.add_argument("action", choices=("sync",))
    parser.add_argument("target", help="issue:N")
    parser.add_argument("--dry-run", action="store_true", help="preview only (the default)")
    _common(parser)


def cmd_epic(context: Context, arguments: argparse.Namespace) -> Outcome:
    kind, number = _split_target(arguments.target)
    if kind != "issue" or number < 1:
        raise UsageError("epic sync takes issue:N")
    data = epic_preview.preview(context.github, number)
    context.console.heading("Read-only epic synchronization preview")
    context.console.line(str(data["proposed_body"]))
    context.console.line(f"Missing sub-issue links: {data['missing_sub_issues']}")
    context.console.line("No issue body or sub-issue links were changed.")
    return Outcome(Result.COMPLETED, EXIT_OK, data)


COMMANDS = (Command("epic", cmd_epic),)
CLI_ONLY = {
    "epic": "read-only, explicit issue-body and link preview; no browser write control",
}
