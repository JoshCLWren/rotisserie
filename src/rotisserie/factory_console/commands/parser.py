"""Build ``baste`` / ``rotisserie factory``: the root parser plus every command.

The command list is not kept here. Each command module declares ``COMMANDS``
and ``add_parser`` (see ``_registry``), and this loader scans the package for
them, so a new command touches only its own module.
"""

from __future__ import annotations

import argparse

from rotisserie.factory_console import provenance
from rotisserie.factory_console.commands import _registry, _shared


def add_parser(
    subcommands: argparse._SubParsersAction[argparse.ArgumentParser],
    *,
    prog: str | None = None,
    epilog: str | None = None,
) -> None:
    factory = subcommands.add_parser(
        "factory",
        help="operate the software factory: start work, watch it, see what happened",
        description=_shared.__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        prog=prog,
        epilog=epilog,
    )
    factory.add_argument("--repo", help="repository running the factory (owner/name)")
    factory.add_argument(
        "--json", action="store_true", help="print one JSON document, no progress text"
    )
    factory.add_argument("--verbose", action="store_true", help="also show raw diagnostic detail")
    factory.add_argument(
        "--progress", action="store_true", help="write one JSON line per step to stderr"
    )
    factory.add_argument(
        "--max-age", type=int, default=0, help="reads: reuse cached GitHub answers"
    )
    factory.add_argument(
        "--version",
        action=provenance.VersionAction,
        help="print the console version and exit",
    )
    commands = factory.add_subparsers(dest="factory_command", metavar="COMMAND")
    _registry.add_parsers(commands)
