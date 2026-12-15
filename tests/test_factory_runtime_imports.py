"""The packaged factory runtime must import every sibling its modules reach for."""

from __future__ import annotations

import ast
import importlib
import shutil
import subprocess
import sys
import tarfile
import zipfile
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


def test_weighted_rotation_is_shipped_and_importable_through_runtime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """factory_model_track_record imports factory_weighted_rotation lazily.

    The installed runtime must carry it (RUNTIME_SOURCES, sourced from the
    checkout scripts) and resolve it from the runtime directory once a
    runtime module has loaded — the path an installed wheel exercises.
    """
    source = "factory/.github/scripts/factory_weighted_rotation.py"
    assert runtime.RUNTIME_SOURCES.get("factory_weighted_rotation") == source
    assert "factory_weighted_rotation" in runtime.RUNTIME_DEPENDENCIES
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setattr(sys, "modules", dict(sys.modules))
    for name in runtime.RUNTIME_SOURCES:
        sys.modules.pop(name, None)
    runtime.module.cache_clear()
    try:
        runtime.module("factory_rotisserie_adopter")
        module = importlib.import_module("factory_weighted_rotation")
        assert module.__name__ == "factory_weighted_rotation"
        assert module.cycle_slots({"a": 1.0}, 1) == {"a": 1}
        assert module.max_gap_bound(801, 800, 1000) == 2000
    finally:
        runtime.module.cache_clear()


def test_derivation_picks_up_new_modules_with_zero_registry_edits(tmp_path: Path) -> None:
    """A new dependency and a new loaded-by-name seed derive automatically."""
    from rotisserie.factory_console import runtime_manifest

    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "factory_dummy_seed.py").write_text("import factory_dummy_new\n")
    (scripts / "factory_dummy_new.py").write_text("VALUE = 1\n")
    console = tmp_path / "console"
    console.mkdir()
    (console / "loader.py").write_text('runtime.module("factory_dummy_seed")\n')

    seeds = runtime_manifest.discover_seeds(console)
    assert "factory_dummy_seed" in seeds
    sources = runtime_manifest.derive_sources(scripts, seeds)
    assert sources["factory_dummy_seed"] == "factory/.github/scripts/factory_dummy_seed.py"
    assert sources["factory_dummy_new"] == "factory/.github/scripts/factory_dummy_new.py"


def test_new_dummy_module_ships_in_sdist_and_wheel(tmp_path: Path) -> None:
    """A new module imported by a shipped module lands in both artifacts.

    Builds the real sdist+wheel with a temporary dummy module wired into a
    shipped host module, then removes both — proving packaging derivation
    picks new modules up with zero shared-file edits.
    """
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv is required to build the dummy-module artifacts")
    dummy = SCRIPTS / "factory_dummy_pickup.py"
    host = SCRIPTS / "factory_roster_cache.py"
    assert not dummy.exists()
    original = host.read_text(encoding="utf-8")
    out_dir = tmp_path / "dist"
    try:
        dummy.write_text("VALUE = 1\n", encoding="utf-8")
        host.write_text(
            original + "\nimport factory_dummy_pickup  # temporary dummy-module test import\n",
            encoding="utf-8",
        )
        subprocess.run(
            [uv, "build", "--sdist", "--wheel", "--out-dir", str(out_dir)],
            cwd=ROOT,
            check=True,
            capture_output=True,
            text=True,
            timeout=900,
        )
        sdist = next(out_dir.glob("*.tar.gz"))
        with tarfile.open(sdist) as archive:
            names = archive.getnames()
        assert any(
            name.endswith("factory/.github/scripts/factory_dummy_pickup.py") for name in names
        )
        wheel = next(out_dir.glob("*.whl"))
        with zipfile.ZipFile(wheel) as archive:
            wheel_names = archive.namelist()
        assert "rotisserie/factory_console/factory_runtime/factory_dummy_pickup.py" in wheel_names
    finally:
        host.write_text(original, encoding="utf-8")
        dummy.unlink(missing_ok=True)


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
