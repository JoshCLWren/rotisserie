"""Command registration: the console's commands are discovered, not hand-listed.

Every command module in this package declares its commands and how to parse
them::

    COMMANDS = (
        Command("alerts", cmd_alerts),
    )

    def add_parser(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
        ...

``parser.py`` builds the ``factory`` parser and asks this module to call each
``add_parser``; ``entry.py`` asks it for the name-to-handler table. Both are
loaders, so adding a command touches only its own module. A module without
``COMMANDS`` is a helper, not a command module.
"""

from __future__ import annotations

import argparse
import importlib
import pkgutil
from collections.abc import Callable, Iterator
from types import ModuleType
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from rotisserie.factory_console.commands._shared import Outcome
    from rotisserie.factory_console.context import Context

Handler = Callable[["Context", argparse.Namespace], "Outcome"]

# The two CLI loaders import this module; they are not command modules.
_LOADERS = frozenset({"entry", "parser"})


def command_modules() -> Iterator[ModuleType]:
    """Import every command module of this package, in name order.

    Private modules (``_shared``, ``_registry``) are helpers, and the two CLI
    loaders are skipped. A module that declares ``COMMANDS`` must also provide
    ``add_parser``; that mismatch fails loudly instead of silently dropping a
    command.
    """
    package = importlib.import_module(__package__ or __name__)
    paths = package.__path__
    for info in sorted(pkgutil.iter_modules(paths), key=lambda item: item.name):
        if info.name.startswith("_") or info.name in _LOADERS:
            continue
        module = importlib.import_module(f"{package.__name__}.{info.name}")
        if not hasattr(module, "COMMANDS"):
            continue
        if not hasattr(module, "add_parser"):
            raise RuntimeError(f"{module.__name__} declares COMMANDS but no add_parser")
        yield module


def add_parsers(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Let every command module add its subparsers."""
    for module in command_modules():
        module.add_parser(commands)


def handlers() -> dict[str, Handler]:
    """Every command name (aliases included) mapped to its handler."""
    found: dict[str, Handler] = {}
    for module in command_modules():
        for command in module.COMMANDS:
            if command.name in found:
                raise RuntimeError(f"command {command.name!r} is registered twice")
            found[command.name] = command.handler
    return found
