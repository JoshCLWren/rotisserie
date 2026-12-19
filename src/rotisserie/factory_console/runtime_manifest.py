"""Which factory runtime modules the console loads, and every file a wheel must carry.

Registrations are derived, not hand-listed (the hand lists were a standing
merge-conflict surface: nearly every factory slice edited this file plus
``pyproject.toml`` and ``overlay-paths.txt``):

- ``RUNTIME_MODULES`` (loaded by name through ``runtime.module()``) is the
  set of ``module("...")`` string literals in the console sources, plus the
  small ``_MANUAL_SEEDS`` tuple for legacy names external callers load by
  string through the public API without a literal in this tree.
- ``RUNTIME_SOURCES`` is the transitive import closure of those seeds over
  the on-disk ``factory/.github/scripts/*.py`` files (plus
  ``factory/scripts/factory_eligibility.py``), plus ``_MANUAL_SOURCES``:
  shipped modules reachable only from unshipped workflow scripts, kept so
  the shipped set stays byte-identical to the former hand list.
- ``RUNTIME_DEPENDENCIES`` is ``RUNTIME_SOURCES`` minus ``RUNTIME_MODULES``.

Adding a module therefore touches no shared registry when it is imported
by a shipped module (closure) or loaded by name with a literal (seeds).
"""

from __future__ import annotations

import ast
import re
from collections.abc import Mapping
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_REPO_ROOT = _HERE.parents[2]
_MANUAL_SEEDS = (
    "factory_model_redline",
    "factory_outside_verdict",
    "factory_redline_cooldown",
    "factory_redline_project",
    "factory_review_model_guard",
)
_MANUAL_SOURCES: dict[str, str] = {
    "factory_assignment_choice": "factory/.github/scripts/factory_assignment_choice.py",
    "factory_discovery": "factory/.github/scripts/factory_discovery.py",
    "factory_eligibility": "factory/scripts/factory_eligibility.py",
    "factory_item_isolation": "factory/.github/scripts/factory_item_isolation.py",
    "factory_model_reservation": "factory/.github/scripts/factory_model_reservation.py",
    "factory_no_progress_retirement": "factory/.github/scripts/factory_no_progress_retirement.py",
    "factory_roster_daily": "factory/.github/scripts/factory_roster_daily.py",
    "factory_semantic_carry": "factory/.github/scripts/factory_semantic_carry.py",
    "factory_semantic_carry_rules": "factory/.github/scripts/factory_semantic_carry_rules.py",
}
_MODULE_LITERAL = re.compile(r'\bmodule\("([A-Za-z0-9_]+)"\)')


def _scripts_dir() -> Path:
    """Scripts directory in a wheel (factory_runtime/) or a checkout."""
    packaged = _HERE / "factory_runtime"
    if packaged.is_dir():
        return packaged
    return _REPO_ROOT / "factory" / ".github" / "scripts"


def discover_seeds(console_dir: Path) -> tuple[str, ...]:
    """Names loaded by literal ``module("...")`` calls under ``console_dir``."""
    found: set[str] = set(_MANUAL_SEEDS)
    packaged = console_dir / "factory_runtime"
    for path in console_dir.rglob("*.py"):
        if packaged in path.parents:
            continue
        found.update(_MODULE_LITERAL.findall(path.read_text(encoding="utf-8", errors="ignore")))
    return tuple(sorted(found))


_OPTIONAL_IMPORT_HANDLERS = frozenset(
    {"ImportError", "ModuleNotFoundError", "Exception", "BaseException"}
)


def _guards_import_error(node: ast.Try) -> bool:
    """Whether a ``try`` statement tolerates a missing optional import."""
    for handler in node.handlers:
        if handler.type is None:
            return True
        if any(
            isinstance(name, ast.Name) and name.id in _OPTIONAL_IMPORT_HANDLERS
            for name in ast.walk(handler.type)
        ):
            return True
    return False


def _imports_of(
    path: Path, *, import_time_only: bool = False, unguarded_deferred: bool = False
) -> set[str]:
    """Top-level module names a script imports.

    By default this includes imports nested anywhere (including function
    bodies). With ``import_time_only`` it includes only imports that execute
    when the module loads: module-scope imports and imports inside
    module-scope statements, not function bodies. With ``unguarded_deferred``
    it includes module-scope imports plus imports at deferred sites that no
    ``try`` guards against an import error.
    """
    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="ignore"))
    except OSError, SyntaxError:
        return set()
    names: set[str] = set()

    def record(node: ast.Import | ast.ImportFrom) -> None:
        if isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                names.add(node.module.split(".")[0])
        else:
            names.update(alias.name.split(".")[0] for alias in node.names)

    class _ImportTimeVisitor(ast.NodeVisitor):
        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            return

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
            return

        def visit_Lambda(self, node: ast.Lambda) -> None:
            return

        def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
            record(node)

        def visit_Import(self, node: ast.Import) -> None:
            record(node)

    def visit_unguarded(node: ast.AST, *, guarded: bool) -> None:
        if isinstance(node, ast.Import | ast.ImportFrom):
            if not guarded:
                record(node)
            return
        if isinstance(node, ast.Lambda):
            return
        if isinstance(node, ast.Try):
            body_guarded = guarded or _guards_import_error(node)
            for statement in node.body:
                visit_unguarded(statement, guarded=body_guarded)
            rest = (*node.orelse, *node.finalbody)
            handlers = tuple(handler for item in node.handlers for handler in item.body)
            for statement in (*rest, *handlers):
                visit_unguarded(statement, guarded=guarded)
            return
        for child in ast.iter_child_nodes(node):
            visit_unguarded(child, guarded=guarded)

    if unguarded_deferred:
        visit_unguarded(tree, guarded=False)
        return names
    if import_time_only:
        _ImportTimeVisitor().visit(tree)
        return names
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names.add(node.module.split(".")[0])
        elif isinstance(node, ast.Import):
            names.update(alias.name.split(".")[0] for alias in node.names)
    return names


def derive_sources(
    scripts_dir: Path,
    seeds: tuple[str, ...],
    manual_sources: Mapping[str, str] | None = None,
    eligibility_dir: Path | None = None,
    *,
    import_time_only: bool = False,
    seed_unguarded_deferred: bool = False,
) -> dict[str, str]:
    """Import closure of ``seeds`` over ``scripts_dir``, keyed by module name.

    Values are checkout-relative source paths; a manual entry whose file is
    absent from the checkout layout is included only when its file exists
    under ``eligibility_dir`` (repo) or the scripts dir (wheel) — in the
    wheel every shipped file sits in its package directory by stem.

    ``import_time_only`` restricts the closure to imports that execute when a
    module loads, for callers that stage a fixed bundle and must cover every
    sibling imported at load time without shipping deferred-import modules.
    ``seed_unguarded_deferred`` also follows lazy imports that the seed
    modules themselves make without an import-error guard, because those
    entry points are executed by the staged bundle.
    """

    def locate(name: str) -> Path | None:
        candidate = scripts_dir / f"{name}.py"
        if candidate.is_file():
            return candidate
        if eligibility_dir is not None:
            candidate = eligibility_dir / f"{name}.py"
            if candidate.is_file():
                return candidate
        return None

    resolved: dict[str, Path] = {}
    seed_names = set(seeds)
    frontier = list(seeds)
    seen: set[str] = set()
    while frontier:
        name = frontier.pop()
        if name in seen:
            continue
        seen.add(name)
        path = locate(name)
        if path is None:
            continue
        resolved[name] = path
        if seed_unguarded_deferred and name in seed_names:
            imports = _imports_of(path, unguarded_deferred=True)
        else:
            imports = _imports_of(path, import_time_only=import_time_only)
        frontier.extend(imports - seen)
    sources: dict[str, str] = {}
    for name in sorted(resolved):
        manual = (manual_sources or {}).get(name)
        sources[name] = manual or f"factory/.github/scripts/{name}.py"
    for name, relative in (manual_sources or {}).items():
        if name not in sources and locate(name) is not None:
            sources[name] = relative
    return sources


RUNTIME_MODULES = discover_seeds(_HERE)
RUNTIME_SOURCES = derive_sources(
    _scripts_dir(),
    RUNTIME_MODULES,
    _MANUAL_SOURCES,
    eligibility_dir=_REPO_ROOT / "factory" / "scripts",
)
RUNTIME_DEPENDENCIES = tuple(sorted(set(RUNTIME_SOURCES) - set(RUNTIME_MODULES)))
