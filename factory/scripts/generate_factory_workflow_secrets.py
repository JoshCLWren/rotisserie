#!/usr/bin/env python3
"""Derive factory provider-secret blocks from the provider registry.

GitHub requires every secret a reusable workflow may read to be declared in
its ``workflow_call.secrets`` block, and every adopter caller to pass those
secrets explicitly. Both blocks are derived here from one source of truth:
the non-anonymous provider credentials in
``factory/.github/scripts/factory_provider_registry.py`` (public
``PROVIDERS``/``ENDPOINT_SUBSTITUTIONS`` API only), plus the small fixed
infrastructure set each workflow declares. Endpoint-substitution names are
repository *variables*, not secrets, so they never appear.

Adding a provider is then: registry entry, run this script with ``--write``.
``--check`` (the default) fails on any drift and is wired into the factory
test suite (``test_factory_workflow_secrets.py``).

Caller pass-throughs cannot use ``secrets: inherit`` for the two large
callers while ``NEON_API_KEY`` stays transitional: the reusable workflows
declare it only so pre-upgrade callers keep failing closed, and new callers
deliberately withhold it. Inheriting would pass a leftover adopter
``NEON_API_KEY`` through and flip ``FACTORY_STATE_REQUIRED`` (the workflows
read ``secrets.NEON_API_KEY != ''``), changing behavior. The withheld set
below is exactly that transitional secret; drop it together with the
declarations when the transitional deprecation ends.
"""
from __future__ import annotations

import argparse
import importlib.util
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REGISTRY_PATH = ROOT / "factory" / ".github" / "scripts" / "factory_provider_registry.py"

# Fixed infrastructure secrets each reusable workflow declares, on top of the
# provider credentials derived from the registry. Keep sorted.
INFRASTRUCTURE_SECRETS: dict[str, frozenset[str]] = {
    "fixed-model-factory-dispatch.yml": frozenset(
        {
            "FACTORY_READER_APP_ID",
            "FACTORY_READER_APP_PRIVATE_KEY",
            "FACTORY_OWNER_REVIEWER_TOKEN",
            "FACTORY_REVIEWER_TOKEN",
            "FACTORY_TURSO_API_TOKEN",
            "FACTORY_TURSO_TOKEN",
            "FACTORY_TURSO_URL",
            "LOCAL_OLLAMA_URL",
            "NEON_API_KEY",
            "OMNIROUTE_API_KEY",
            "OPENCODE_GO_CLIENT_ID",
            "OPENROUTER_API_KEY",
            "OPENROUTER_JEV_API_KEY",
            "PR_REBASE_TOKEN",
            "REVIEW_PROVIDER_URL",
            "ROTISSERIE_DEPLOY_KEY",
        }
    ),
    "free-model-factory-entry.yml": frozenset(
        {
            "FACTORY_READER_APP_ID",
            "FACTORY_READER_APP_PRIVATE_KEY",
            "FACTORY_TURSO_TOKEN",
            "FACTORY_TURSO_URL",
            "FACTORY_WORKER_48_APP_ID",
            "FACTORY_WORKER_48_APP_PRIVATE_KEY",
            "FACTORY_WORKER_48_INSTALLATION_ID",
            "NEON_API_KEY",
            "OMNIROUTE_API_KEY",
            "OMNIROUTE_MANAGEMENT_API_KEY",
            "OPENCODE_GO_CLIENT_ID",
            "OPENROUTER_API_KEY",
            "PR_REBASE_TOKEN",
            "ROTISSERIE_FACTORY_APP_ID",
            "ROTISSERIE_FACTORY_APP_PRIVATE_KEY",
            "ROTISSERIE_FACTORY_INSTALLATION_ID",
        }
    ),
    "free-model-factory-run.yml": frozenset(
        {
            "FACTORY_READER_APP_ID",
            "FACTORY_READER_APP_PRIVATE_KEY",
            "FACTORY_TURSO_TOKEN",
            "FACTORY_TURSO_URL",
            "FACTORY_WORKER_48_APP_ID",
            "FACTORY_WORKER_48_APP_PRIVATE_KEY",
            "FACTORY_WORKER_48_INSTALLATION_ID",
            "NEON_API_KEY",
            "OMNIROUTE_API_KEY",
            "OMNIROUTE_MANAGEMENT_API_KEY",
            "OPENCODE_GO_CLIENT_ID",
            "OPENROUTER_API_KEY",
            "PR_REBASE_TOKEN",
            "ROTISSERIE_FACTORY_APP_ID",
            "ROTISSERIE_FACTORY_APP_PRIVATE_KEY",
            "ROTISSERIE_FACTORY_INSTALLATION_ID",
        }
    ),
}

# Declared by the reusable workflows but never passed by new callers (see the
# module docstring). Removing an entry here must coincide with removing the
# declaration.
WITHHELD_FROM_CALLERS = frozenset({"NEON_API_KEY"})

TARGETS: tuple[tuple[Path, str], ...] = (
    (ROOT / ".github" / "workflows" / "fixed-model-factory-dispatch.yml", "reusable"),
    (ROOT / ".github" / "workflows" / "free-model-factory-entry.yml", "reusable"),
    (ROOT / ".github" / "workflows" / "free-model-factory-run.yml", "reusable"),
    (ROOT / "factory" / "install" / "callers" / "fixed-model-factory-dispatch.yml", "caller"),
    (ROOT / "factory" / "install" / "callers" / "free-model-factory-entry.yml", "caller"),
)

_HEADER = re.compile(r"^    secrets:\s*$")
_ENTRY = re.compile(r"^      ([A-Z0-9_]+):")
_DESCRIPTION = re.compile(r"^        description: (.*)$")


def _load_registry():
    spec = importlib.util.spec_from_file_location("factory_provider_registry", REGISTRY_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def provider_secrets() -> set[str]:
    """Non-anonymous provider credentials, minus variable-sourced names."""
    registry = _load_registry()
    variable_sourced = {name for _placeholder, name in registry.ENDPOINT_SUBSTITUTIONS}
    secrets: set[str] = set()
    for provider in registry.PROVIDERS.values():
        if provider.anonymous:
            continue
        secrets.add(provider.credential)
        secrets.update(provider.additional_credentials)
    return secrets - variable_sourced


def expected_secrets(workflow: str, kind: str) -> set[str]:
    declared = provider_secrets() | INFRASTRUCTURE_SECRETS[workflow]
    if kind == "caller":
        declared -= WITHHELD_FROM_CALLERS
    return declared


def _locate_block(lines: list[str], path: Path) -> tuple[int, int]:
    headers = [i for i, line in enumerate(lines) if _HEADER.match(line)]
    if len(headers) != 1:
        raise ValueError(f"{path}: expected one bare 'secrets:' block, found {len(headers)}")
    start = headers[0] + 1
    end = start
    while end < len(lines):
        line = lines[end]
        if line.strip() and (len(line) - len(line.lstrip(" "))) < 6:
            break
        end += 1
    while end > start and not lines[end - 1].strip():
        end -= 1
    return start, end


def _parse_reusable_block(block: list[str]) -> dict[str, dict[str, object]]:
    entries: dict[str, dict[str, object]] = {}
    comments: list[str] = []
    current: str | None = None
    for line in block:
        if not line.strip():
            continue
        if line.lstrip().startswith("#"):
            comments.append(line)
            continue
        entry = _ENTRY.match(line)
        if entry:
            current = entry.group(1)
            entries[current] = {"comments": comments, "description": None}
            comments = []
            continue
        description = _DESCRIPTION.match(line)
        if description and current:
            entries[current]["description"] = description.group(1)
    return entries


def _order(expected: set[str], current: list[str]) -> list[str]:
    """Existing order kept; new names slot in alphabetically among survivors."""
    ordered = [name for name in current if name in expected]
    for name in sorted(expected - set(ordered)):
        position = next((i for i, seen in enumerate(ordered) if seen > name), len(ordered))
        ordered.insert(position, name)
    return ordered


def _duplicates(names: list[str]) -> list[str]:
    seen: set[str] = set()
    duplicates: set[str] = set()
    for name in names:
        if name in seen:
            duplicates.add(name)
        seen.add(name)
    return sorted(duplicates)


def render_block(path: Path, kind: str, block: list[str]) -> list[str]:
    expected = expected_secrets(path.name, kind)
    current = [m.group(1) for line in block if (m := _ENTRY.match(line))]
    duplicate = _duplicates(current)
    if duplicate:
        raise ValueError(f"{path}: duplicate secret keys in secrets block: {duplicate}")
    ordered = _order(expected, current)
    if kind == "caller":
        return [f"      {name}: ${{{{ secrets.{name} }}}}" for name in ordered]
    parsed = _parse_reusable_block(block)
    rendered: list[str] = []
    for name in ordered:
        entry = parsed.get(name)
        if entry:
            rendered.extend(entry["comments"])  # type: ignore[arg-type]
            rendered.append(f"      {name}:")
            if entry["description"]:
                rendered.append(f"        description: {entry['description']}")
        else:
            rendered.append(f"      {name}:")
        rendered.append("        required: false")
    return rendered


def drift() -> dict[str, tuple[set[str], set[str]]]:
    """Map of path -> (missing from file, extra in file) for out-of-sync blocks."""
    problems: dict[str, tuple[set[str], set[str]]] = {}
    for path, kind in TARGETS:
        lines = path.read_text(encoding="utf-8").split("\n")
        start, end = _locate_block(lines, path)
        block = lines[start:end]
        current = {m.group(1) for line in block if (m := _ENTRY.match(line))}
        expected = expected_secrets(path.name, kind)
        if block != render_block(path, kind, block):
            problems[str(path)] = (expected - current, current - expected)
    return problems


def write_blocks() -> list[str]:
    # Render every block first so a malformed block (for example duplicate
    # keys) refuses the whole write instead of rewriting some files.
    planned: list[tuple[Path, list[str], int, int, list[str]]] = []
    for path, kind in TARGETS:
        lines = path.read_text(encoding="utf-8").split("\n")
        start, end = _locate_block(lines, path)
        rendered = render_block(path, kind, lines[start:end])
        if rendered != lines[start:end]:
            planned.append((path, lines, start, end, rendered))
    changed: list[str] = []
    for path, lines, start, end, rendered in planned:
        lines[start:end] = rendered
        path.write_text("\n".join(lines), encoding="utf-8")
        changed.append(str(path))
    return changed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="fail on drift (default)")
    mode.add_argument("--write", action="store_true", help="rewrite blocks from the registry")
    args = parser.parse_args(argv)
    try:
        if args.write:
            for path in write_blocks():
                print(f"rewrote secrets block: {path}")
            return 0
        problems = drift()
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    for path, (missing, extra) in sorted(problems.items()):
        if missing:
            print(f"{path}: declared/passed by derivation but missing: {sorted(missing)}")
        if extra:
            print(f"{path}: present but not derived: {sorted(extra)}")
        if not missing and not extra:
            print(f"{path}: block order/format differs from derivation")
    if problems:
        print("run: python3 factory/scripts/generate_factory_workflow_secrets.py --write")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
