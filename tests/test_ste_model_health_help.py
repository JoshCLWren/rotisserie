"""Part of #700: gate registered backoffs and model-health reset help."""

from __future__ import annotations

import argparse
import re
from pathlib import Path

from rotisserie.factory_console.commands import backoffs, health_reset
from tests.test_factory_console_ste_gate import _finding_lines, _run_vale


def _help_corpus() -> dict[str, str]:
    root = argparse.ArgumentParser()
    subparsers = root.add_subparsers(dest="command")
    for module in (backoffs, health_reset):
        module.add_parser(subparsers)
    items: dict[str, str] = {}

    def add(name: str, text: str | None) -> None:
        if text and text != argparse.SUPPRESS:
            items[f"{name}.txt"] = text

    def visit(parser: argparse.ArgumentParser, name: str) -> None:
        add(f"{name}-description", parser.description)
        # The shared helper removes command examples. Backoffs aligns its explanatory
        # prose in a separate column; include that exact visible column as well.
        for number, line in enumerate((parser.description or "").splitlines()):
            if line.lstrip().startswith("baste backoffs"):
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


def test_model_health_help_passes_ste(tmp_path: Path) -> None:
    corpus = _help_corpus()
    assert {
        "factory-backoffs-summary.txt",
        "factory-backoffs-description.txt",
        "factory-backoffs-quota_only-help.txt",
        "factory-backoffs-yes-help.txt",
        "factory-health-summary.txt",
        "factory-health-description.txt",
        "factory-health-model-help.txt",
        "factory-health-source-help.txt",
        "factory-health-yes-help.txt",
    } <= corpus.keys()
    assert sum(name.startswith("factory-backoffs-example-") for name in corpus) == 1
    code, data = _run_vale(tmp_path / "model-health", corpus)
    assert code == 0, "\n".join(_finding_lines(data))
    assert _finding_lines(data) == []
