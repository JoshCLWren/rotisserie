"""Part of #700: gate visible help registered by the incident command."""

from __future__ import annotations

import argparse
import re
from pathlib import Path

from rotisserie.factory_console.commands import incident
from tests.test_factory_console_ste_gate import _finding_lines, _run_vale


def _help_corpus() -> dict[str, str]:
    root = argparse.ArgumentParser()
    subparsers = root.add_subparsers(dest="command")
    incident.add_parser(subparsers)
    items: dict[str, str] = {}

    def add(name: str, text: str | None) -> None:
        if text and text != argparse.SUPPRESS:
            items[f"{name}.txt"] = text

    def visit(parser: argparse.ArgumentParser, name: str) -> None:
        add(f"{name}-description", parser.description)
        for number, line in enumerate((parser.description or "").splitlines()):
            if line.lstrip().startswith("baste incident"):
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

    visit(root, "factory")
    return items


def test_incident_help_passes_ste(tmp_path: Path) -> None:
    corpus = _help_corpus()
    assert {
        "factory-incident-summary.txt",
        "factory-incident-description.txt",
        "factory-incident-attempts-help.txt",
        "factory-incident-reason-help.txt",
    } <= corpus.keys()
    assert sum(name.startswith("factory-incident-example-") for name in corpus) == 3
    code, data = _run_vale(tmp_path / "incident", corpus)
    assert code == 0, "\n".join(_finding_lines(data))
    assert _finding_lines(data) == []
