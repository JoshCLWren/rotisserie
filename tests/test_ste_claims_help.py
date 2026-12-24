"""Part of #700: gate registered claim, assignment and lease help."""

from __future__ import annotations

import argparse
from pathlib import Path

from rotisserie.factory_console.commands import assign, claims, leases
from tests.test_factory_console_ste_gate import _finding_lines, _run_vale


def _help_corpus() -> dict[str, str]:
    root = argparse.ArgumentParser()
    subparsers = root.add_subparsers(dest="command")
    for module in (assign, claims, leases):
        module.add_parser(subparsers)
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


def test_claims_help_passes_ste(tmp_path: Path) -> None:
    corpus = _help_corpus()
    assert {
        "factory-assign-summary.txt",
        "factory-assign-description.txt",
        "factory-assigned-summary.txt",
        "factory-claim-summary.txt",
        "factory-finish-summary.txt",
        "factory-follow-summary.txt",
        "factory-follow-timeout-help.txt",
        "factory-label-event-summary.txt",
        "factory-leases-summary.txt",
        "factory-leases-verdict-help.txt",
        "factory-leases-release_expired-help.txt",
    } <= corpus.keys()
    code, data = _run_vale(tmp_path / "claims", corpus)
    assert code == 0, "\n".join(_finding_lines(data))
    assert _finding_lines(data) == []
