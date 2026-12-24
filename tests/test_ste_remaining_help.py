"""Part of #700: gate additional operator command help in one corpus."""

from __future__ import annotations

import argparse
import re
from pathlib import Path

from rotisserie.factory_console import commands
from tests.test_factory_console_ste_gate import _finding_lines, _run_vale

# Separate from prior corpus tests and active command/control parity work.
COMMANDS = (
    "answer",
    "approve",
    "attempts",
    "splits",
    "ci-watchdog",
    "db-usage",
    "drain",
    "heal",
    "migrations",
    "outcome",
    "pause",
    "resume",
    "refresh",
    "reopen",
    "parks",
    "run",
    "schema",
    "allow-self-review",
    "store",
    "sync",
    "conflicts",
    "unstick",
    "watch",
)


def _help_corpus() -> dict[str, str]:
    root = argparse.ArgumentParser()
    commands.add_parser(root.add_subparsers(dest="command"))
    factories = next(
        action for action in root._actions if isinstance(action, argparse._SubParsersAction)
    )
    factory = factories.choices["factory"]
    registry = next(
        action for action in factory._actions if isinstance(action, argparse._SubParsersAction)
    )
    items: dict[str, str] = {}

    def add(name: str, text: str | None) -> None:
        if text and text != argparse.SUPPRESS:
            items[f"{name}.txt"] = text

    def visit(parser: argparse.ArgumentParser, name: str) -> None:
        add(f"{name}-description", parser.description)
        for number, line in enumerate((parser.description or "").splitlines()):
            if line.lstrip().startswith("baste "):
                _, *explanation = re.split(r" {2,}", line.lstrip(), maxsplit=1)
                if explanation:
                    add(f"{name}-example-{number}", explanation[0])
        for action in parser._actions:
            add(f"{name}-{action.dest}-help", action.help)
            if isinstance(action, argparse._SubParsersAction):
                for summary in action._choices_actions:
                    add(f"{name}-{summary.dest}-summary", summary.help)
                for label, child in action.choices.items():
                    visit(child, f"{name}-{label}")

    for name in COMMANDS:
        summary = next(action for action in registry._choices_actions if action.dest == name)
        add(f"{name}-summary", summary.help)
        visit(registry.choices[name], name)
    return items


def test_remaining_help_passes_ste(tmp_path: Path) -> None:
    corpus = _help_corpus()
    assert {f"{name}-summary.txt" for name in COMMANDS} <= corpus.keys()
    examples = {
        "answer": 1,
        "ci-watchdog": 4,
        "db-usage": 3,
        "drain": 5,
        "refresh": 3,
        "schema": 2,
        "allow-self-review": 1,
        "store": 2,
    }
    for name, count in examples.items():
        assert sum(key.startswith(f"{name}-example-") for key in corpus) == count
    code, data = _run_vale(tmp_path / "remaining-help", corpus)
    assert code == 0, "\n".join(_finding_lines(data))
    assert _finding_lines(data) == []
