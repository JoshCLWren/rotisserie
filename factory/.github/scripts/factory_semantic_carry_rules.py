"""Pure carry rules: patch-path parsing, execution-context classification, and the carry decision.

Split out of ``factory_semantic_carry.py``, which may only shrink: this
module owns the fail-closed definitions (issue #520) with no I/O. A path is
safe only when provably inert documentation; a resolution counts only when
every blob token is present and the result matches a parent. Unknown input
never carries.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

import factory_outside_approval as outside

HEAD_RE = re.compile(r"^[0-9a-f]{40}$")
MAX_RESOLUTION_PATHS = 64

# Dependency manifests and lockfiles, by lowercased basename at any depth.
DEPENDENCY_BASENAMES = frozenset(
    {
        "package.json",
        "package-lock.json",
        "pnpm-lock.yaml",
        "pnpm-workspace.yaml",
        "yarn.lock",
        "bun.lockb",
        "requirements.txt",
        "pyproject.toml",
        "pipfile",
        "pipfile.lock",
        "poetry.lock",
        "uv.lock",
        "cargo.toml",
        "cargo.lock",
        "go.mod",
        "go.sum",
        "go.work",
        "go.work.sum",
        "gemfile",
        "gemfile.lock",
        "composer.json",
        "composer.lock",
        "pom.xml",
        "build.gradle",
        "build.gradle.kts",
        "settings.gradle",
        "settings.gradle.kts",
        "setup.py",
        "build.py",
    }
)
DEPENDENCY_SUFFIXES = (".csproj", ".fsproj", ".vcxproj")
# Root-level build/config basenames (matched against the lowercased basename).
ROOT_CONTEXT_BASENAMES = frozenset({"makefile", "vercel.json", "tox.ini", "setup.cfg"})
CONTEXT_TOP_DIRS = frozenset({"config", ".config"})
# The only paths provably outside the execution context: inert documentation.
# Anything else — code, config, scripts, workflows, unknown extensions,
# malformed paths — voids the carry (fail closed, never default-open).
INERT_SUFFIXES = (".md", ".rst", ".txt")
INERT_BASENAMES = frozenset({"license", "notice", "authors", "changelog"})
CONFLICT_MARKERS = ("<<<<<<<", ">>>>>>>", "|||||||")
VETO_VERDICTS = frozenset({"repair", "reject"})


@dataclass(frozen=True)
class Resolution:
    path: str
    result: str | None
    parents: tuple[str | None, ...]


@dataclass(frozen=True)
class CarryDecision:
    carried: bool
    reason: str
    patch_id: str = ""


def changed_paths(diff: str) -> tuple[str, ...] | None:
    """Paths a unified diff changes, or ``None`` when they cannot be determined.

    Only the ``---``/``+++`` headers of each file section count, so added
    content that merely looks like a header cannot invent a path. Quoted
    paths fail closed: the caller then carries nothing.
    """
    if not diff or not diff.strip():
        return None
    paths: list[str] = []
    seen: set[str] = set()
    sections = 0
    in_header = False
    saw_old = saw_new = False

    def take(raw: str, prefix: str) -> bool:
        target = raw.split("\t", 1)[0].strip()
        if target == "/dev/null":
            return True
        if target.startswith('"') or not target.startswith(prefix):
            return False
        path = target[len(prefix) :]
        if path and path not in seen:
            seen.add(path)
            paths.append(path)
        return True

    for line in diff.split("\n"):
        if line.startswith("diff --git "):
            # A section without both headers (binary, mode/rename-only) has
            # paths this reader cannot prove: fail closed with None.
            if sections and not (saw_old and saw_new):
                return None
            sections += 1
            in_header = True
            saw_old = saw_new = False
        elif in_header and line.startswith("--- "):
            if not take(line[4:], "a/"):
                return None
            saw_old = True
        elif in_header and line.startswith("+++ "):
            if not take(line[4:], "b/"):
                return None
            saw_new = True
        elif line.startswith("@@"):
            if in_header and not (saw_old and saw_new):
                return None
            in_header = False
    if sections and not (saw_old and saw_new):
        return None
    return tuple(paths) if sections and paths else None


def is_execution_context_path(path: str, reviewed_paths: frozenset[str]) -> bool:
    """Whether a base-side changed path could alter the reviewed code's execution context.

    Fail closed: only provably inert documentation (a ``docs/`` file or a
    text basename outside ``.github/``) is classified safe. Every other
    path — controller-loaded scripts, nested config, root build files such
    as ``setup.py``, unknown extensions, malformed paths — voids the carry.
    """
    if not isinstance(path, str) or not path.strip():
        return True
    normalized = path[2:] if path.startswith("./") else path
    if normalized in reviewed_paths:
        return True
    parts = normalized.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return True
    base = parts[-1].lower()
    if base in DEPENDENCY_BASENAMES or base.endswith(DEPENDENCY_SUFFIXES):
        return True
    if base.startswith("requirements-") and base.endswith((".txt", ".in")):
        return True
    if base == ".env" or base.startswith(".env."):
        return True
    if parts[0] in CONTEXT_TOP_DIRS or ".github" in parts:
        return True
    if len(parts) == 1 and (
        base in ROOT_CONTEXT_BASENAMES
        or base.startswith("dockerfile")
        or base.startswith("docker-compose")
        or (base.startswith("tsconfig") and base.endswith(".json"))
        or base.endswith((".toml", ".ini", ".cfg"))
    ):
        return True
    if parts[0] == "docs" and len(parts) > 1:
        return False
    return not (base in INERT_BASENAMES or base.endswith(INERT_SUFFIXES))


def has_conflict_markers(diff: str) -> bool:
    """Whether a changed line carries a merge-conflict marker."""
    return any(
        len(line) > 1 and line[0] in "+-" and line[1:].startswith(CONFLICT_MARKERS)
        for line in diff.split("\n")
    )


def decide(
    *,
    approved_diff: str | None,
    current_diff: str | None,
    base_side_paths: Iterable[str] | None,
    resolutions: Iterable[Resolution] | None,
) -> CarryDecision:
    """Whether an approval of ``approved_diff`` carries to ``current_diff``.

    ``base_side_paths`` are the paths the base branch changed since the
    approved head branched; ``resolutions`` are the merge-tip resolutions
    (empty for a linear sync). ``None`` for any input fails closed.
    """
    approved = outside.patch_identity(approved_diff or "")
    current = outside.patch_identity(current_diff or "")
    if approved is None or current is None:
        return CarryDecision(False, "patch identity could not be computed for both heads")
    if approved != current:
        return CarryDecision(False, "the patch changed since the approval")
    reviewed = changed_paths(current_diff or "")
    if reviewed is None:
        return CarryDecision(False, "the current patch's paths could not be determined")
    if has_conflict_markers(current_diff or ""):
        return CarryDecision(False, "the current patch contains conflict markers")
    if resolutions is None:
        return CarryDecision(False, "merge resolution could not be determined")
    for resolution in resolutions:
        # A missing/unreadable blob (None) is never a match: not even
        # None-in-(None, None). Any unknown token voids the carry.
        if (
            not resolution.result
            or not resolution.parents
            or any(not parent for parent in resolution.parents)
        ):
            return CarryDecision(
                False, f"merge resolution blob could not be read for {resolution.path}"
            )
        if resolution.result not in resolution.parents:
            return CarryDecision(False, f"substantive conflict resolution in {resolution.path}")
    if base_side_paths is None:
        return CarryDecision(False, "base-side changes since the approval are unknown")
    reviewed_set = frozenset(reviewed)
    for path in base_side_paths:
        if not isinstance(path, str) or not path.strip():
            return CarryDecision(False, "base-side change path could not be classified")
        if is_execution_context_path(path, reviewed_set):
            return CarryDecision(False, f"execution-context path changed by the sync: {path}")
    return CarryDecision(
        True, f"carried across a pure sync: patch-id {current[0]} unchanged", current[0]
    )
