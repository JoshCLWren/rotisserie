"""Packaging/carriage contract tests split out of test_factory_console."""

from __future__ import annotations

from rotisserie.factory_console import runtime


def test_wheel_ships_every_runtime_module_the_console_loads() -> None:
    # The wheel force-include table is derived by hatch_build from the
    # manifest (no per-module entries in pyproject); every derived source
    # exists on disk at its manifest path.
    import tomllib
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    config = tomllib.loads((root / "pyproject.toml").read_text())
    included = config["tool"]["hatch"]["build"]["targets"]["wheel"]["force-include"]
    assert not [key for key in included if key.startswith("factory/.github/scripts/")]
    assert set(runtime.RUNTIME_MODULES) <= set(runtime.RUNTIME_SOURCES)
    for name, source in runtime.RUNTIME_SOURCES.items():
        assert (root / source).is_file()
