"""The native extension links on macOS, where a dylib may not leave Python symbols undefined."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

CONFIG = Path(__file__).resolve().parents[1] / "factory" / "native" / ".cargo" / "config.toml"


@pytest.mark.parametrize("target", ["aarch64-apple-darwin", "x86_64-apple-darwin"])
def test_macos_targets_resolve_python_symbols_at_load_time(target: str) -> None:
    rustflags = tomllib.loads(CONFIG.read_text(encoding="utf-8"))["target"][target]["rustflags"]

    assert rustflags == ["-C", "link-arg=-undefined", "-C", "link-arg=dynamic_lookup"]
