"""``baste approve``: record an outside approval at a PR's exact current head."""

from __future__ import annotations

import argparse

from rotisserie.factory_console.commands._shared import EXIT_OK, Outcome, _split_target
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
