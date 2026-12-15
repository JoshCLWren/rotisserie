"""Add the Cargo extension and the build provenance to Hatch's wheels."""

from __future__ import annotations

import importlib.util
import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from runpy import run_path
from tempfile import mkdtemp
from typing import Any

from hatchling.builders.hooks.plugin.interface import BuildHookInterface
from packaging.tags import sys_tags

PROVENANCE = "rotisserie/factory_console/build_provenance.json"
GIT_TIMEOUT = 15


def _git(directory: Path, *arguments: str) -> str | None:
    """A read-only git answer, or None outside a checkout or without git."""
    try:
        result = subprocess.run(
            ["git", "-C", str(directory), *arguments],
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT,
            check=False,
        )
    except OSError:
        return None
    except subprocess.TimeoutExpired:
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def provenance(root: Path, now: datetime | None = None) -> dict[str, object]:
    """The source revision this wheel is built from; empty fields when there is no git tree.

    ``baste --version`` and ``baste doctor`` read this back from the installed
    package, so an install built from a stale checkout is visible instead of
    silently missing merged fixes.
    """
    moment = (now or datetime.now(UTC)).isoformat().replace("+00:00", "Z")
    checkout = _git(root, "rev-parse", "--show-toplevel")
    if checkout is None:
        return {
            "revision": "",
            "branch": "",
            "dirty": False,
            "built_at": moment,
            "source": "",
            "origin": "",
        }
    changed = _git(checkout, "status", "--porcelain", "--untracked-files=no") or ""
    return {
        "revision": _git(checkout, "rev-parse", "HEAD") or "",
        "branch": _git(checkout, "rev-parse", "--abbrev-ref", "HEAD") or "",
        # Untracked build output is normal; tracked modifications are not.
        "dirty": bool(changed.strip()),
        "built_at": moment,
        "source": checkout,
        "origin": _git(checkout, "config", "--get", "remote.origin.url") or "",
    }


def runtime_sources(root: Path) -> dict[str, str]:
    """Derived runtime-module sources from the console manifest (no hand list).

    Loaded by path so the build needs no installed package; the manifest
    derives its registrations from the on-disk scripts and console seeds.
    Fails loudly on a missing scripts directory, an empty derivation, a
    runtime module with no shipped source, or a derived source whose file
    is absent — a silently incomplete wheel/sdist must never build.
    """
    scripts_dir = root / "factory" / ".github" / "scripts"
    if not scripts_dir.is_dir():
        raise RuntimeError(f"runtime scripts directory missing: {scripts_dir}")
    manifest = root / "src" / "rotisserie" / "factory_console" / "runtime_manifest.py"
    spec = importlib.util.spec_from_file_location("rotisserie_runtime_manifest_build", manifest)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"runtime manifest not found: {manifest}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    sources = module.RUNTIME_SOURCES
    if not isinstance(sources, dict) or not sources:
        raise RuntimeError("derived runtime sources are empty; refusing to build")
    modules = module.RUNTIME_MODULES
    uncovered = [name for name in modules if name not in sources]
    if uncovered:
        raise RuntimeError(f"derived runtime sources do not cover runtime modules: {uncovered}")
    missing = [rel for rel in sources.values() if not (root / str(rel)).is_file()]
    if missing:
        raise RuntimeError(f"derived runtime sources missing on disk: {missing}")
    return {str(name): str(rel) for name, rel in sources.items()}


class CustomBuildHook(BuildHookInterface):  # type: ignore[misc]
    def initialize(self, version: str, build_data: dict[str, Any]) -> None:
        include = "force_include_editable" if version == "editable" else "force_include"
        force_include = build_data.setdefault(include, {})
        root = Path(self.root)
        for name, relative in runtime_sources(root).items():
            destination = (
                f"rotisserie/factory_console/factory_runtime/{name}.py"
                if self.target_name == "wheel"
                else relative
            )
            force_include[str(root / relative)] = destination
        if self.target_name != "wheel":
            return
        builder = run_path(str(root / "factory/native/build_extension.py"))
        artifact = str(builder["build"]())
        filename = builder["extension_filename"]()
        build_data[include][artifact] = filename
        # Keep the generated record alive until Hatch assembles the wheel.
        self._provenance_dir = Path(mkdtemp(prefix="rotisserie-provenance-"))
        record = self._provenance_dir / "build_provenance.json"
        record.write_text(json.dumps(provenance(Path(self.root)), sort_keys=True), encoding="utf-8")
        build_data[include][str(record)] = PROVENANCE
        build_data["pure_python"] = False
        if version != "editable":
            platform = next(
                tag.platform
                for tag in sys_tags()
                if not tag.platform.startswith(("manylinux", "musllinux"))
            )
            build_data["tag"] = f"cp314-abi3-{platform}"
