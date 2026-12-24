"""Part of #700: gate visible help registered by the reporting and telemetry command modules."""

from __future__ import annotations

import argparse
import re
from pathlib import Path

from rotisserie.factory_console.commands import (
    burndown,
    crashes,
    failures,
    recap,
    report,
    scorecard,
    stats,
    turning,
)
from tests.test_factory_console_ste_gate import _finding_lines, _run_vale


def _help_corpus() -> dict[str, str]:
    root = argparse.ArgumentParser()
    subparsers = root.add_subparsers(dest="command")
    for module in (burndown, crashes, failures, recap, report, scorecard, stats, turning):
        module.add_parser(subparsers)
    items: dict[str, str] = {}

    def add(name: str, text: str | None) -> None:
        if text and text != argparse.SUPPRESS:
            items[f"{name}.txt"] = text

    def visit(parser: argparse.ArgumentParser, name: str) -> None:
        add(f"{name}-description", parser.description)
        # The shared helper removes command examples. These commands align their explanatory
        # prose in a separate column; include that exact visible column as well.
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

    visit(root, "factory")
    return items


def test_reporting_help_passes_ste(tmp_path: Path) -> None:
    corpus = _help_corpus()
    assert {
        "factory-report-summary.txt",
        "factory-scorecard-summary.txt",
        "factory-scorecard-description.txt",
        "factory-burndown-summary.txt",
        "factory-burndown-description.txt",
        "factory-stats-summary.txt",
        "factory-recap-summary.txt",
        "factory-recap-description.txt",
        "factory-turning-summary.txt",
        "factory-turning-description.txt",
        "factory-failures-summary.txt",
        "factory-crashes-summary.txt",
        "factory-crashes-description.txt",
    } <= corpus.keys()
    for name in ("scorecard", "burndown", "turning", "crashes"):
        assert sum(key.startswith(f"factory-{name}-example-") for key in corpus) == 3
    code, data = _run_vale(tmp_path / "reporting", corpus)
    assert code == 0, "\n".join(_finding_lines(data))
    assert _finding_lines(data) == []
