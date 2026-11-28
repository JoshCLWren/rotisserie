"""The packaged factory runtime must import every sibling its modules reach for."""

from __future__ import annotations

import ast
import importlib
import sys
from pathlib import Path

import pytest

from rotisserie.factory_console import runtime

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "factory" / ".github" / "scripts"


def test_runtime_sources_ship_every_sibling_they_import() -> None:
    """A sibling missing from RUNTIME_SOURCES is absent from the installed wheel."""
    for name, source in runtime.RUNTIME_SOURCES.items():
        for node in ast.walk(ast.parse((ROOT / source).read_text())):
            if isinstance(node, ast.ImportFrom) and node.level == 0:
                targets = [node.module or ""]
            elif isinstance(node, ast.Import):
                targets = [alias.name for alias in node.names]
            else:
                continue
            for target in targets:
                sibling = target.split(".")[0]
                if (SCRIPTS / f"{sibling}.py").is_file():
                    assert sibling in runtime.RUNTIME_SOURCES, f"{name} imports unshipped {sibling}"


def test_deferred_sibling_imports_resolve_after_module_returns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setattr(sys, "modules", dict(sys.modules))
    for name in runtime.RUNTIME_SOURCES:
        sys.modules.pop(name, None)
    runtime.module.cache_clear()
    try:
        runtime.module("factory_rotisserie_adopter")
        deferred = next(name for name in runtime.RUNTIME_DEPENDENCIES if name not in sys.modules)
        assert importlib.import_module(deferred).__name__ == deferred
    finally:
        runtime.module.cache_clear()
