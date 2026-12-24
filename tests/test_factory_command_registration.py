"""Every ``baste`` command is registered by its own module; the loaders hold no list.

``parser.py`` and ``entry.py`` derive the inventory from the ``commands``
package (precedent: ``runtime_manifest.py``, #613). ``BASELINE`` is the
inventory at the refactor's base commit, ``104a03ca``, plus intentional new
commands (including checkpoint-cleanup in #778), including
the ``who`` and ``explain`` aliases. A command added later edits only its own
module, so this frozen set is the parity contract for the move, not a cap.
"""

from __future__ import annotations

import argparse
import ast
import importlib
import pkgutil
import re
from pathlib import Path

from rotisserie.factory_console.commands import _registry
from rotisserie.factory_console.commands.entry import HANDLERS
from rotisserie.factory_console.commands.parser import add_parser

BASELINE = frozenset(
    {
        "alerts",
        "answer",
        "allow-self-review",
        "approve",
        "assign",
        "assigned",
        "attempts",
        "backoffs",
        "board",
        "burndown",
        "cache-trim",
        "cancel",
        "checks",
        "checkpoint-cleanup",
        "ci-stats",
        "ci-watchdog",
        "claim",
        "close",
        "conflicts",
        "crashes",
        "db-usage",
        "disposition",
        "doctor",
        "drain",
        "epic",
        "estimate",
        "estimate-history",
        "explain",
        "failures",
        "finish",
        "follow",
        "glossary",
        "groom",
        "handoff",
        "heal",
        "health",
        "history",
        "incident",
        "label-event",
        "labels",
        "leases",
        "limits",
        "lint",
        "migrations",
        "models",
        "next",
        "outcome",
        "outcomes",
        "park-plan",
        "parks",
        "pause",
        "prioritize",
        "providers",
        "prs",
        "re-age",
        "ready",
        "recap",
        "refill",
        "refresh",
        "release",
        "renew",
        "reopen",
        "report",
        "reserve-next",
        "resume",
        "review",
        "revoke",
        "run",
        "runs",
        "schema",
        "scorecard",
        "settings",
        "splits",
        "stats",
        "status",
        "store",
        "sync",
        "turning",
        "unstick",
        "use",
        "wait-for-work",
        "watch",
        "who",
        "why",
    }
)
COMMANDS_DIR = (
    Path(__file__).resolve().parents[1] / "src" / "rotisserie" / "factory_console" / "commands"
)


def parsed_names() -> set[str]:
    root = argparse.ArgumentParser()
    add_parser(root.add_subparsers())
    factory = next(
        action for action in root._actions if isinstance(action, argparse._SubParsersAction)
    ).choices["factory"]
    commands = next(
        action for action in factory._actions if isinstance(action, argparse._SubParsersAction)
    )
    return set(commands.choices)


def test_the_parser_inventory_is_the_frozen_baseline() -> None:
    assert parsed_names() == BASELINE


def test_the_dispatch_table_is_the_frozen_baseline() -> None:
    assert set(HANDLERS) == BASELINE


def test_parser_and_dispatch_agree() -> None:
    assert parsed_names() == set(HANDLERS)


def test_aliases_dispatch_to_the_same_handler() -> None:
    assert HANDLERS["who"] is HANDLERS["status"]
    assert HANDLERS["explain"] is HANDLERS["why"]


def test_every_declaring_module_is_discovered() -> None:
    discovered = {module.__name__ for module in _registry.command_modules()}
    package = importlib.import_module("rotisserie.factory_console.commands")
    for info in pkgutil.iter_modules(package.__path__):
        if info.name.startswith("_") or info.name in {"entry", "parser"}:
            continue
        module = importlib.import_module(f"{package.__name__}.{info.name}")
        if hasattr(module, "COMMANDS"):
            assert module.__name__ in discovered, (
                f"{module.__name__} declares COMMANDS but is not scanned"
            )


def test_a_module_that_parses_must_declare_commands() -> None:
    """Helpers may exist, but an add_parser outside the scan would be unreachable."""
    for path in sorted(COMMANDS_DIR.glob("*.py")):
        if path.name.startswith("_") or path.name in {"entry.py", "parser.py"}:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        defines = any(
            isinstance(node, ast.FunctionDef) and node.name == "add_parser" for node in tree.body
        )
        if defines:
            module = importlib.import_module(f"rotisserie.factory_console.commands.{path.stem}")
            assert hasattr(module, "COMMANDS"), f"{path.name} defines add_parser without COMMANDS"


def test_the_parser_loader_declares_no_subcommand() -> None:
    source = (COMMANDS_DIR / "parser.py").read_text(encoding="utf-8")
    declared = set(re.findall(r'\.add_parser\(\s*"([^"]+)"', source))
    assert declared == {"factory"}


def test_the_dispatch_loader_has_no_hand_written_table() -> None:
    source = (COMMANDS_DIR / "entry.py").read_text(encoding="utf-8")
    assert "cmd_" not in source
    assert re.search(r"^HANDLERS = _registry\.handlers\(\)$", source, re.MULTILINE)
