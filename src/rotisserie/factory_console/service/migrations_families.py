"""Adopter migration-family declarations: validation and allocation scheme.

The same ``[[migrations]]`` tables ``factory_migration_families`` validates
for the merge gate, read here from the adopter's config on the default
branch. Scheme (sequential vs unique) is derived from the declared version
pattern: a pattern admitting a ``U`` prefix is a unique-number family.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Mapping
from dataclasses import dataclass

CONFIG_PATH = ".rotisserie/config.toml"
DEFAULT_FAMILY = {"family": "alembic", "directory": "alembic/versions/"}
NAME_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
DIRECTORY_RE = re.compile(r"(?:[A-Za-z0-9_.-]+/)+")


class MigrationsUnavailableError(RuntimeError):
    """The adopter's migration config cannot be trusted as read."""


@dataclass(frozen=True)
class Family:
    name: str
    directory: str
    version_pattern: str | None = None
    increasing: bool = False
    fixture_command: str = ""

    def owns(self, path: str) -> bool:
        return path.startswith(self.directory)

    def version_of(self, filename: str) -> int | None:
        if self.version_pattern is None:
            return None
        match = _compiled(self.version_pattern).fullmatch(filename)
        digits = match.group("version") if match else ""
        return int(digits) if digits.isdigit() else None

    @property
    def scheme(self) -> str:
        """``unique`` when the pattern admits ``U`` files, else ``sequential``.

        The declared pattern is the authority (main's applied set owns the
        fact); probing it with a synthetic name reads the alternation
        without parsing regex grammar.
        """
        if self.version_pattern is None:
            return "unordered"
        if _allows_prefix(self.version_pattern, "U"):
            return "unique"
        return "sequential"

    @property
    def new_prefix(self) -> str:
        """The prefix a newly minted migration in this family carries."""
        return {"unique": "U", "sequential": "V"}.get(self.scheme, "")


@functools.cache
def _compiled(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern)


@functools.cache
def _allows_prefix(pattern: str, prefix: str) -> bool:
    return _compiled(pattern).fullmatch(f"{prefix}1__probe.sql") is not None


def _one_family(raw: object, position: int) -> Family:
    where = f"[[migrations]] entry {position} in {CONFIG_PATH} on the default branch"
    if not isinstance(raw, Mapping):
        raise MigrationsUnavailableError(f"{where} must be a table")
    name, directory = raw.get("family"), raw.get("directory")
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        raise MigrationsUnavailableError(f"{where}: family must be a lowercase name")
    if not isinstance(directory, str) or not DIRECTORY_RE.fullmatch(directory):
        raise MigrationsUnavailableError(f"{where}: directory must be a relative path ending in /")
    increasing = raw.get("increasing", False)
    if not isinstance(increasing, bool):
        raise MigrationsUnavailableError(f"{where}: increasing must be true or false")
    fixture = raw.get("fixture_command", "")
    if not isinstance(fixture, str) or (fixture and not fixture.strip()):
        raise MigrationsUnavailableError(f"{where}: fixture_command must be a non-empty string")
    pattern = raw.get("version")
    if pattern is None:
        if increasing:
            raise MigrationsUnavailableError(f"{where}: increasing needs a version pattern")
        return Family(name, directory, None, False, fixture.strip())
    if not isinstance(pattern, str):
        raise MigrationsUnavailableError(f"{where}: version must be a regular expression")
    try:
        compiled = re.compile(pattern)
    except re.error as exc:
        raise MigrationsUnavailableError(
            f"{where}: version is not a valid pattern: {exc}"
        ) from None
    if "version" not in compiled.groupindex:
        raise MigrationsUnavailableError(f"{where}: version must name a (?P<version>...) group")
    return Family(name, directory, pattern, increasing, fixture.strip())


def families_from_config(config: Mapping[str, object]) -> tuple[Family, ...]:
    """The declared families, validated like the merge gate's; Alembic when none are."""
    if "migrations" not in config:
        return (_one_family(DEFAULT_FAMILY, 1),)
    raw = config.get("migrations")
    if not isinstance(raw, list | tuple) or not raw:
        raise MigrationsUnavailableError(f"[[migrations]] in {CONFIG_PATH} must list a family")
    found = tuple(_one_family(entry, n) for n, entry in enumerate(raw, start=1))
    names = [family.name for family in found]
    if len(set(names)) != len(names):
        raise MigrationsUnavailableError(f"[[migrations]] in {CONFIG_PATH} repeats a family name")
    for first in found:
        for other in found:
            if first is not other and other.owns(first.directory):
                raise MigrationsUnavailableError(
                    f"[[migrations]] directories overlap: {first.directory} and {other.directory}"
                )
    return found
