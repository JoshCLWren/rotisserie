"""Read a split shell entry together with its module directory.

Split entries (free-model-factory-worker, its primitives, and the local
factory heartbeat) keep function areas in a module directory beside the
entry. Tests that extract or assert on a whole script read the entry plus
its modules here, in sourced order, instead of duplicating the walk.
"""

from __future__ import annotations

from pathlib import Path


def entry_plus_modules(entry: Path, stem: str) -> str:
    """Entry text followed by its sorted module directory."""
    modules = "".join(
        path.read_text(encoding="utf-8")
        for path in sorted((entry.parent / stem).glob("*.sh"))
    )
    return entry.read_text(encoding="utf-8") + modules


def script_text(entry: Path) -> str:
    """A worker script's text: the entry plus its module directory, if any."""
    return entry_plus_modules(entry, entry.stem)


def primitives_text(entry: Path) -> str:
    """Primitives entry with modules spliced above the legacy-loop sentinel."""
    text = entry.read_text(encoding="utf-8")
    module_dir = entry.parent / "free-model-factory-worker-primitives"
    modules = "".join(
        path.read_text(encoding="utf-8") for path in sorted(module_dir.glob("*.sh"))
    )
    sentinel = "\nensure_owner_label\n"
    if sentinel in text:
        at = text.index(sentinel) + 1
        return text[:at] + modules + text[at:]
    return text + modules


def staged_paths(entry: Path) -> set[str]:
    """Paths a worker stages, derived from the canonical staging manifest."""
    staging = script_text(entry).split("stage_trusted_review_controller() {", 1)[1]
    call = staging.split('stage_trusted_bundle "$trusted_dir"', 1)[1].splitlines()[0]
    groups: dict[str, set[str]] = {}
    manifest = entry.parent / "factory-staging-manifest.txt"
    for line in manifest.read_text(encoding="utf-8").splitlines():
        if line and not line.startswith("#"):
            group, path = line.split()
            groups.setdefault(group, set()).add(path)
    staged: set[str] = set()
    for group in call.split():
        staged |= groups[group]
    return staged
