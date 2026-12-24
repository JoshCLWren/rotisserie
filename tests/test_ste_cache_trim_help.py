"""Part of #700: gate the visible cache-trim command help."""

from __future__ import annotations

import argparse
from pathlib import Path

from rotisserie.factory_console.commands import cache_trim
from tests.test_factory_console_ste_gate import _finding_lines, _run_vale


def _parser() -> tuple[
    argparse.ArgumentParser, argparse._SubParsersAction[argparse.ArgumentParser]
]:
    root = argparse.ArgumentParser()
    commands = root.add_subparsers(dest="command")
    cache_trim.add_parser(commands)
    return root, commands


def _help_corpus() -> dict[str, str]:
    _, commands = _parser()
    parser = commands.choices["cache-trim"]
    summary = next(
        action.help for action in commands._choices_actions if action.dest == "cache-trim"
    )
    assert summary
    corpus = {
        "cache-trim-summary.txt": summary,
        "cache-trim-description.txt": parser.description or "",
    }
    for action in parser._actions:
        if action.help and action.help != argparse.SUPPRESS:
            corpus[f"cache-trim-{action.dest}-help.txt"] = action.help
    return corpus


def test_cache_trim_registered_help_passes_ste(tmp_path: Path) -> None:
    corpus = _help_corpus()
    assert {
        "cache-trim-summary.txt",
        "cache-trim-description.txt",
        "cache-trim-config-help.txt",
        "cache-trim-apply-help.txt",
    } <= corpus.keys()
    code, data = _run_vale(tmp_path / "cache-trim", corpus)
    assert code == 0, "\n".join(_finding_lines(data))
    assert _finding_lines(data) == []


def test_cache_trim_help_only_preserves_parser_contract() -> None:
    root, _ = _parser()
    plan = root.parse_args(["cache-trim", "--config", "/path/disk.toml"])
    apply = root.parse_args(["cache-trim", "--config", "/path/disk.toml", "--apply"])
    assert plan.config == apply.config == Path("/path/disk.toml")
    assert plan.apply is False
    assert apply.apply is True
    description = _help_corpus()["cache-trim-description.txt"]
    assert "baste cache-trim --config /path/disk.toml\n" in description
    assert "baste cache-trim --config /path/disk.toml --apply\n" in description
