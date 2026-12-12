"""Trim shared ``CARGO_TARGET_DIR`` caches by age.

Workers that export one shared ``CARGO_TARGET_DIR`` leave a cache that the
per-tag target cleanup never touches, because it is not named after a dead
worker. This module trims such a cache in place:

* ``incremental/`` and ``examples/`` under each cargo profile directory are
  regenerable and go whole;
* ``deps/`` artifacts go when nothing touched them (the newer of access and
  modification time) for ``idle_hours``.

Roots and the age threshold come from the existing ``[disk]`` settings
(``target_roots`` and ``idle_hours``), the same file ``baste`` already reads for
host disk cleanup. Nothing is deleted:

* outside a configured root (any candidate that is a symlink, or reaches a
  path outside the root once resolved, is refused);
* from a cache that a running cargo or rustc process uses. A cargo or rustc
  process whose target directory cannot be determined counts as using every
  cache, so unreadable process state fails closed.

``plan`` only reports; ``trim`` deletes what ``plan`` judged safe after
checking again.
"""

from __future__ import annotations

import glob
import os
import shutil
import stat
import tomllib
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Protocol

PROFILE_MARKER = ".fingerprint"
WHOLE_DIRS = ("incremental", "examples")
BUILD_PROCESSES = ("cargo", "rustc", "rustdoc", "clippy-driver", "rustfmt", "sccache")
SEARCH_DEPTH = 4  # root/<cache>/<triple>/<profile> is the deepest layout cargo makes
KEYS = {"target_roots", "idle_hours"}


class CacheTrimConfigError(ValueError):
    """The ``[disk]`` configuration cannot drive cache trimming."""


@dataclass(frozen=True)
class TrimSettings:
    target_roots: tuple[str, ...]  # glob patterns; each match is a cache root
    idle_hours: float

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def load_settings(config: Path) -> TrimSettings:
    """Read ``target_roots`` and ``idle_hours`` from ``[disk]`` in ``config``."""
    try:
        data = tomllib.loads(config.read_text(encoding="utf-8"))
    except OSError as exc:
        raise CacheTrimConfigError(f"cannot read {config}: {exc.strerror or exc}") from exc
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise CacheTrimConfigError(f"{config} is not valid TOML text: {exc}") from exc
    section = data.get("disk")
    if not isinstance(section, dict):
        raise CacheTrimConfigError(f"{config} has no [disk] table")
    roots = section.get("target_roots")
    if (
        not isinstance(roots, list)
        or not roots
        or not all(isinstance(root, str) and os.path.isabs(root) for root in roots)
    ):
        raise CacheTrimConfigError("[disk] target_roots must be a list of absolute paths")
    idle = section.get("idle_hours")
    if isinstance(idle, bool) or not isinstance(idle, int | float) or idle < 0:
        raise CacheTrimConfigError("[disk] idle_hours must be a number of hours, 0 or more")
    return TrimSettings(tuple(roots), float(idle))


# Processes ----------------------------------------------------------------------------


class Builds(Protocol):
    """Which build processes run, and which directories they hold."""

    def in_use(self) -> BuildUse: ...


@dataclass(frozen=True)
class BuildUse:
    targets: tuple[Path, ...] = ()  # CARGO_TARGET_DIR values: the cache or any parent of it
    open_paths: tuple[Path, ...] = ()  # working directories and open files: inside the cache
    unknown: bool = False  # a build process whose target directory could not be read

    def holds(self, cache: Path) -> bool:
        if self.unknown:
            return True
        resolved = cache.resolve()
        return any(
            t == resolved or t in resolved.parents or resolved in t.parents for t in self.targets
        ) or any(held == resolved or resolved in held.parents for held in self.open_paths)


@dataclass
class ProcBuilds:
    """Reads ``/proc`` for cargo and rustc processes and the directories they hold."""

    root: Path = Path("/proc")

    def in_use(self) -> BuildUse:
        targets: set[Path] = set()
        open_paths: set[Path] = set()
        unknown = False
        try:
            entries = [entry for entry in self.root.iterdir() if entry.name.isdigit()]
        except OSError:
            return BuildUse(unknown=True)
        for entry in entries:
            if not self._is_build(entry):
                continue
            found = self._paths(entry)
            if found is None:
                unknown = True
            else:
                targets.update(found[0])
                open_paths.update(found[1])
        return BuildUse(tuple(sorted(targets)), tuple(sorted(open_paths)), unknown)

    def _is_build(self, entry: Path) -> bool:
        try:
            name = (entry / "comm").read_text(encoding="utf-8").strip()
        except OSError:
            return False  # exited between listing and reading
        return name in BUILD_PROCESSES or name.startswith("cargo-")

    def _paths(self, entry: Path) -> tuple[set[Path], set[Path]] | None:
        """(target dirs, held paths) of the process; None when its environment is unreadable."""
        try:
            environment = (entry / "environ").read_bytes()
        except OSError:
            return None
        targets: set[Path] = set()
        held: set[Path] = set()
        for pair in environment.split(b"\0"):
            key, _, value = pair.decode("utf-8", "replace").partition("=")
            if key == "CARGO_TARGET_DIR" and value.startswith("/"):
                targets.add(Path(value))
        for link in (entry / "cwd", *_listdir(entry / "fd")):
            try:
                target = os.readlink(link)
            except OSError:
                continue
            if target.startswith("/"):
                held.add(Path(target.removesuffix(" (deleted)")))
        return targets, held


def _listdir(path: Path) -> list[Path]:
    try:
        return list(path.iterdir())
    except OSError:
        return []


# Planning -----------------------------------------------------------------------------


@dataclass(frozen=True)
class Candidate:
    kind: str  # incremental | examples | deps
    path: str
    size: int
    cache: str  # the profile directory it belongs to
    root: str  # the configured root it must stay inside

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True)
class Skipped:
    cache: str
    reason: str

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True)
class TrimPlan:
    candidates: tuple[Candidate, ...]
    skipped: tuple[Skipped, ...]

    @property
    def total(self) -> int:
        return sum(item.size for item in self.candidates)

    def to_dict(self) -> dict[str, object]:
        return {
            "candidates": [item.to_dict() for item in self.candidates],
            "skipped": [item.to_dict() for item in self.skipped],
            "reclaimable_total": self.total,
        }


@dataclass(frozen=True)
class Trimmed:
    kind: str
    path: str
    size: int
    ok: bool
    text: str

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def _blocks(info: os.stat_result) -> int:
    return int(getattr(info, "st_blocks", 0)) * 512 or info.st_size


def _walk(path: Path) -> Iterator[os.stat_result]:
    """Every entry under ``path``, never following a symlink or leaving its device."""
    try:
        device = path.lstat().st_dev
    except OSError:
        return
    stack = [path]
    while stack:
        directory = stack.pop()
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    yield info
                    if stat.S_ISDIR(info.st_mode) and info.st_dev == device:
                        stack.append(Path(entry.path))
        except OSError:
            continue


def tree_size(path: Path) -> int:
    """Bytes deleting ``path`` frees; a file linked from elsewhere frees nothing."""
    try:
        top = path.lstat()
    except OSError:
        return 0
    if not stat.S_ISDIR(top.st_mode):
        return _blocks(top) if top.st_nlink <= 1 else 0
    return _blocks(top) + sum(
        _blocks(info) for info in _walk(path) if stat.S_ISDIR(info.st_mode) or info.st_nlink <= 1
    )


def contained(path: Path, root: Path) -> bool:
    """Is ``path`` inside ``root`` with no symlink on the way and none at the end?"""
    if not path.is_relative_to(root):
        return False
    current = root
    for part in path.relative_to(root).parts:
        current = current / part
        if current.is_symlink():
            return False
    return Path(os.path.realpath(path)).is_relative_to(os.path.realpath(root))


def _roots(settings: TrimSettings) -> list[Path]:
    found: list[Path] = []
    for pattern in settings.target_roots:
        for match in sorted(glob.glob(pattern)):
            path = Path(match)
            if path.is_dir() and not path.is_symlink() and path not in found:
                found.append(path)
    return found


def _profiles(root: Path) -> list[Path]:
    """Cargo profile directories (holding ``deps`` and ``.fingerprint``) under ``root``."""
    found: list[Path] = []

    def visit(directory: Path, depth: int) -> None:
        if (directory / "deps").is_dir() and (directory / PROFILE_MARKER).is_dir():
            found.append(directory)
            return
        if depth >= SEARCH_DEPTH:
            return
        try:
            children = sorted(
                child for child in directory.iterdir() if child.is_dir() and not child.is_symlink()
            )
        except OSError:
            return
        for child in children:
            visit(child, depth + 1)

    visit(root, 0)
    return found


@dataclass
class Trimmer:
    settings: TrimSettings
    builds: Builds
    clock: Callable[[], float]
    sizer: Callable[[Path], int] = tree_size

    @property
    def idle_seconds(self) -> float:
        return self.settings.idle_hours * 3600

    def plan(self) -> TrimPlan:
        use = self.builds.in_use()
        candidates: list[Candidate] = []
        skipped: list[Skipped] = []
        for root in _roots(self.settings):
            for profile in _profiles(root):
                if not contained(profile, root):
                    skipped.append(Skipped(str(profile), "outside the configured root"))
                elif use.holds(profile):
                    skipped.append(Skipped(str(profile), "a running cargo or rustc uses it"))
                else:
                    candidates.extend(self._candidates(root, profile))
        candidates.sort(key=lambda item: (-item.size, item.path))
        return TrimPlan(tuple(candidates), tuple(skipped))

    def _candidates(self, root: Path, profile: Path) -> list[Candidate]:
        found: list[Candidate] = []
        for name in WHOLE_DIRS:
            path = profile / name
            if path.is_dir() and contained(path, root):
                found.append(self._candidate(name, path, profile, root))
        deps = profile / "deps"
        if contained(deps, root):
            found.extend(
                self._candidate("deps", path, profile, root)
                for path in self._stale(deps)
                if contained(path, root)
            )
        return found

    def _candidate(self, kind: str, path: Path, profile: Path, root: Path) -> Candidate:
        return Candidate(kind, str(path), self.sizer(path), str(profile), str(root))

    def _stale(self, deps: Path) -> list[Path]:
        """Entries of ``deps`` neither read nor written for ``idle_hours``."""
        now = self.clock()
        stale: list[Path] = []
        try:
            entries = sorted(deps.iterdir())
        except OSError:
            return []
        for path in entries:
            try:
                info = path.lstat()
            except OSError:
                continue
            if stat.S_ISLNK(info.st_mode):
                continue
            newest = max(info.st_atime, info.st_mtime)
            if stat.S_ISDIR(info.st_mode):
                newest = max([newest, *(max(i.st_atime, i.st_mtime) for i in _walk(path))])
            if now - newest >= self.idle_seconds:
                stale.append(path)
        return stale

    def trim(self, plan: TrimPlan) -> list[Trimmed]:
        """Delete the plan's candidates, re-checking roots and build processes first."""
        roots = {str(root): root for root in _roots(self.settings)}
        results: list[Trimmed] = []
        for item in plan.candidates:
            path = Path(item.path)
            root = roots.get(item.root)
            if root is None or not contained(path, root):
                results.append(
                    Trimmed(item.kind, item.path, 0, False, "outside the configured roots")
                )
                continue
            if not path.exists():
                results.append(Trimmed(item.kind, item.path, 0, False, "already gone"))
                continue
            if self.builds.in_use().holds(Path(item.cache)):
                results.append(
                    Trimmed(
                        item.kind, item.path, 0, False, "kept: a running cargo or rustc uses it"
                    )
                )
                continue
            if item.kind == "deps" and self._fresh(path):
                results.append(Trimmed(item.kind, item.path, 0, False, "kept: used since the scan"))
                continue
            results.append(self._delete(item, path))
        return results

    def _fresh(self, path: Path) -> bool:
        return path not in self._stale(path.parent)

    def _delete(self, item: Candidate, path: Path) -> Trimmed:
        errors: list[str] = []

        def failed(function: object, failed_path: str, error: BaseException) -> None:
            del function
            errors.append(f"{failed_path}: {error}")

        if path.is_dir():
            shutil.rmtree(path, onexc=failed)
        else:
            try:
                path.unlink()
            except OSError as exc:
                errors.append(f"{path}: {exc.strerror or exc}")
        if errors:
            return Trimmed(item.kind, item.path, 0, False, f"partly removed: {errors[0]}")
        return Trimmed(item.kind, item.path, item.size, True, "removed")


def reclaimed(results: list[Trimmed]) -> int:
    return sum(result.size for result in results if result.ok)
