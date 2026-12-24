"""Read-only preview of retention of closed-job work checkpoints."""

from __future__ import annotations

import argparse
from dataclasses import asdict

from rotisserie.factory_console.commands._shared import EXIT_OK, Command, Outcome, _common
from rotisserie.factory_console.context import Context
from rotisserie.factory_console.service.checkpoint_github import inventory
from rotisserie.factory_console.tracker import Result


def add_parser(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = commands.add_parser(
        "checkpoint-cleanup", help="Preview saved branches eligible for retirement"
    )
    parser.add_argument("--dry-run", action="store_true", help="preview only (the default)")
    _common(parser)


def cmd(context: Context, arguments: argparse.Namespace) -> Outcome:
    # Explicit CLI flags rather than persistent or per-command cached inventory.
    context.github.cached_reads = False
    found = inventory(context.repo, context.github.gh)
    for reason, count in sorted(found.reasons.items()):
        context.console.line(f"{reason}: {count}")
    key = "would_delete"
    for row in found.candidates:
        context.console.line(f"{key}: {row.name} {row.sha}")
    return Outcome(
        Result.COMPLETED,
        EXIT_OK,
        {"counts": found.reasons, key: [asdict(row) for row in found.candidates]},
    )


COMMANDS = (Command("checkpoint-cleanup", cmd),)
CLI_ONLY = {
    "checkpoint-cleanup": "read-only checkpoint inventory for handoff to repository maintainers",
}
