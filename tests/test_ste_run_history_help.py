"""Part of #700: gate visible help registered by the runs, history and estimate command modules."""

from __future__ import annotations

import argparse
from pathlib import Path

from rotisserie.factory_console.commands import estimate, history, runs
from tests.test_factory_console_ste_gate import _finding_lines, _run_vale


def _help_corpus() -> dict[str, str]:
    root = argparse.ArgumentParser()
    subparsers = root.add_subparsers(dest="command")
    for module in (runs, history, estimate):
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


def test_run_history_help_passes_ste(tmp_path: Path) -> None:
    corpus = _help_corpus()
    assert {
        "factory-runs-summary.txt",
        "factory-runs-description.txt",
        "factory-runs-limit-help.txt",
        "factory-ci-stats-summary.txt",
        "factory-ci-stats-description.txt",
        "factory-ci-stats-event-help.txt",
        "factory-history-summary.txt",
        "factory-use-summary.txt",
        "factory-estimate-summary.txt",
        "factory-estimate-description.txt",
        "factory-estimate-via-help.txt",
        "factory-estimate-history-summary.txt",
    } <= corpus.keys()
    code, data = _run_vale(tmp_path / "run-history", corpus)
    assert code == 0, "\n".join(_finding_lines(data))
    assert _finding_lines(data) == []
