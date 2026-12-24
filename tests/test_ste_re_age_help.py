"""Part of #700: gate visible help registered by the re_age command."""

from __future__ import annotations

import argparse
import re
from pathlib import Path

from rotisserie.factory_console.commands import re_age
from tests.test_factory_console_ste_gate import _finding_lines, _run_vale


def _help_corpus() -> dict[str, str]:
    root = argparse.ArgumentParser()
    subparsers = root.add_subparsers(dest="command")
    re_age.add_parser(subparsers)
    items: dict[str, str] = {}

    def add(name: str, text: str | None) -> None:
        if text and text != argparse.SUPPRESS:
            items[f"{name}.txt"] = text

    def visit(parser: argparse.ArgumentParser, name: str) -> None:
        add(f"{name}-description", parser.description)
        for number, line in enumerate((parser.description or "").splitlines()):
            if line.lstrip().startswith("baste re-age"):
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


def test_re_age_help_passes_ste(tmp_path: Path) -> None:
    corpus = _help_corpus()
    assert {
        "factory-re-age-summary.txt",
        "factory-re-age-description.txt",
        "factory-re-age-pulls-help.txt",
        "factory-re-age-stale-help.txt",
        "factory-re-age-dry_run-help.txt",
    } <= corpus.keys()
    assert sum(name.startswith("factory-re-age-example-") for name in corpus) == 4
    code, data = _run_vale(tmp_path / "re_age", corpus)
    assert code == 0, "\n".join(_finding_lines(data))
    assert _finding_lines(data) == []
