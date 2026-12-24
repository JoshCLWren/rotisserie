"""Part of #700: gate visible help registered by the close/groom command module."""

from __future__ import annotations

import argparse
from pathlib import Path

from rotisserie.factory_console.commands import models
from tests.test_factory_console_ste_gate import _finding_lines, _run_vale


def _help_corpus() -> dict[str, str]:
    root = argparse.ArgumentParser()
    models.add_parser(root.add_subparsers(dest="command"))
    items: dict[str, str] = {}

    def add(name: str, text: str | None) -> None:
        if text and text != argparse.SUPPRESS:
            items[f"{name}.txt"] = text

    def visit(parser: argparse.ArgumentParser, name: str) -> None:
        add(f"{name}-description", parser.description)
        for action in parser._actions:
            add(f"{name}-{action.dest}-help", action.help)
            if isinstance(action, argparse._SubParsersAction):
                for summary in action._choices_actions:
                    add(f"{name}-{summary.dest}-summary", summary.help)
                for label, child in action.choices.items():
                    visit(child, f"{name}-{label}")

    visit(root, "factory")
    return items


def test_close_groom_help_passes_ste(tmp_path: Path) -> None:
    corpus = _help_corpus()
    assert {
        "factory-close-summary.txt",
        "factory-close-description.txt",
        "factory-close-reason-help.txt",
        "factory-groom-summary.txt",
        "factory-groom-description.txt",
        "factory-groom-inventory-summary.txt",
        "factory-groom-apply-summary.txt",
        "factory-groom-apply-yes-help.txt",
    } <= corpus.keys()
    code, data = _run_vale(tmp_path / "close-groom", corpus)
    assert code == 0, "\n".join(_finding_lines(data))
    assert _finding_lines(data) == []
