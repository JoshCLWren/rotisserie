"""``baste approve``: record an outside approval at a PR's exact current head."""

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
from rotisserie.factory_console.service import approval
from rotisserie.factory_console.tracker import Result


def cmd_approve(context: Context, arguments: argparse.Namespace) -> Outcome:
    kind, number = _split_target(arguments.what)
    if kind != "pr":
        raise UsageError("approve takes a pull request: pr:N")
    try:
        result = approval.approve(
            context.github,
            number,
            arguments.model,
            arguments.note or "",
            dry_run=arguments.dry_run,
        )
    except ValueError as exc:
        raise UsageError(str(exc)) from None
    if arguments.dry_run:
        context.console.line(f"Would post this outside approval on PR #{number}:")
    else:
        context.console.ok(
            f"Posted an outside approval on PR #{number} at {result.head[:12]} "
            f"(Model: {result.model})"
        )
    context.console.line(result.body)
    return Outcome(Result.COMPLETED, EXIT_OK, result.to_dict())


def add_parser(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    ok = commands.add_parser(
        "approve",
        help="record an outside approval at a PR's current head",
        description="Post the owner-account approval comment that meets the merge requirement. "
        "The reviewer model must differ from the head author. "
        "GitHub rejects a formal self-approval.",
    )
    ok.add_argument("what", help="pr:N")
    ok.add_argument("--model", required=True, help="reviewer model id")
    ok.add_argument("--note", default="", help="review note. The command adds the head SHA")
    ok.add_argument("--dry-run", action="store_true", help="print without a comment")
    _common(ok)


COMMANDS = (Command("approve", cmd_approve),)
