"""``baste`` is the factory console without the ``rotisserie factory`` prefix."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from pathlib import Path

import pytest

from rotisserie import baste
from rotisserie.factory_console import provenance


def test_baste_parses_factory_commands_at_the_top_level() -> None:
    arguments = baste.parser().parse_args(["factory", "--json", "why", "issue:12"])
    assert arguments.command == "factory"
    assert arguments.factory_command == "why"
    assert arguments.json is True


def test_building_the_parser_does_not_read_provenance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--version is lazy so commands that promise no subprocess never run git."""
    reads: list[bool] = []

    def read() -> str:
        reads.append(True)
        return "unused"

    monkeypatch.setattr(provenance, "version_text", read)
    baste.parser()
    assert reads == []


def test_baste_routes_every_word_to_the_factory_console(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[argparse.Namespace] = []

    def console(arguments: argparse.Namespace) -> int:
        seen.append(arguments)
        return 0

    monkeypatch.setattr("rotisserie.baste.factory_commands.main", console)
    assert baste.main(["status"]) == 0
    assert seen[0].factory_command == "status"


def test_baste_web_opens_the_local_control_room(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[list[str]] = []

    def rotisserie(arguments: Sequence[str]) -> int:
        seen.append(list(arguments))
        return 0

    monkeypatch.setattr("rotisserie.cli.main", rotisserie)
    assert baste.main(["web", "--port", "9000"]) == 0
    assert seen == [["web", "--port", "9000"]]


def test_baste_help_names_baste(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        baste.main(["status", "--help"])
    assert capsys.readouterr().out.startswith("usage: baste status")


def test_baste_version_prints_the_package_version_and_provenance(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from rotisserie import __version__

    monkeypatch.setattr(provenance, "is_editable", lambda: False)
    with pytest.raises(SystemExit) as raised:
        baste.main(["--version"])
    assert raised.value.code == 0
    version, provenance_line = capsys.readouterr().out.strip().splitlines()
    assert version == f"baste {__version__}"
    assert provenance_line.startswith("built from ")


def test_baste_version_reads_a_live_editable_checkout(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from rotisserie import __version__

    revision = "1f4a94f0" + "0" * 32
    monkeypatch.setattr(provenance, "is_editable", lambda: True)
    monkeypatch.setattr(provenance, "editable_checkout", lambda: tmp_path)
    monkeypatch.setattr(
        provenance,
        "run_git",
        lambda directory, arguments: f"# branch.oid {revision}\n# branch.head main\n",
    )
    with pytest.raises(SystemExit) as raised:
        baste.main(["--version"])
    assert raised.value.code == 0
    version, provenance_line = capsys.readouterr().out.strip().splitlines()
    assert version == f"baste {__version__}"
    assert provenance_line == "live editable install from 1f4a94f on main, clean"
