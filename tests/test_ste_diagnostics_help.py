"""Part of #700: gate visible help registered by the diagnostic and readiness command modules."""

from __future__ import annotations

import argparse
import re
from pathlib import Path

from rotisserie.factory_console.commands import health, prs, ready, status, why
from tests.test_factory_console_ste_gate import _finding_lines, _run_vale


def _help_corpus() -> dict[str, str]:
    root = argparse.ArgumentParser()
    subparsers = root.add_subparsers(dest="command")
    for module in (health, prs, ready, status, why):
        module.add_parser(subparsers)
    items: dict[str, str] = {}

    def add(name: str, text: str | None) -> None:
        if text and text != argparse.SUPPRESS:
            items[f"{name}.txt"] = text

    def visit(parser: argparse.ArgumentParser, name: str) -> None:
        add(f"{name}-description", parser.description)
        # The shared helper removes command examples. Ready aligns their explanatory
        # prose in a separate column; include that exact visible column as well.
        for number, line in enumerate((parser.description or "").splitlines()):
            if line.lstrip().startswith("baste ready"):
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


def test_diagnostics_help_passes_ste(tmp_path: Path) -> None:
    corpus = _help_corpus()
    assert {
        "factory-status-summary.txt",
        "factory-cancel-summary.txt",
        "factory-prs-summary.txt",
        "factory-prs-description.txt",
        "factory-prs-ready-help.txt",
        "factory-checks-summary.txt",
        "factory-review-summary.txt",
        "factory-ready-summary.txt",
        "factory-ready-description.txt",
        "factory-why-summary.txt",
        "factory-why-description.txt",
        "factory-next-summary.txt",
        "factory-next-description.txt",
        "factory-doctor-summary.txt",
        "factory-doctor-fix-help.txt",
        "factory-outcomes-summary.txt",
        "factory-outcomes-description.txt",
        "factory-limits-summary.txt",
    } <= corpus.keys()
    assert sum(name.startswith("factory-ready-example-") for name in corpus) == 3
    code, data = _run_vale(tmp_path / "diagnostics", corpus)
    assert code == 0, "\n".join(_finding_lines(data))
    assert _finding_lines(data) == []
