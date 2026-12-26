"""Adopter-declared migration families: parsing and version reads (Rotisserie #366)."""

from __future__ import annotations

from typing import Any

import factory_migration_families as families
import pytest
from factory_adopter import AdopterConfigError

REFINERY = {
    "family": "refinery",
    "directory": "native/migrate/migrations/",
    "version": r"^V(?P<version>[0-9]+)__[A-Za-z0-9_]+\.sql$",
}
ALEMBIC = {"family": "alembic", "directory": "alembic/versions/"}
BOTH = families.families({"migrations": [REFINERY, ALEMBIC]})


def test_alembic_is_the_default_and_refinery_is_declared() -> None:
    assert [f.name for f in families.families({})] == ["alembic"]
    assert [f.name for f in BOTH] == ["refinery", "alembic"]
    assert families.fingerprint(BOTH) != families.fingerprint(families.families({}))


@pytest.mark.parametrize(
    "entry",
    [
        {**REFINERY, "version": r"^V([0-9]+)__.*\.sql$"},
        {**REFINERY, "version": "("},
        {**REFINERY, "directory": "/abs/"},
        {**REFINERY, "directory": "no-slash"},
        {**REFINERY, "family": "Refinery!"},
    ],
)
def test_an_invalid_family_fails_closed(entry: dict[str, Any]) -> None:
    with pytest.raises(AdopterConfigError):
        families.families({"migrations": [entry]})


def test_repeated_or_nested_families_fail_closed() -> None:
    with pytest.raises(AdopterConfigError):
        families.families({"migrations": [REFINERY, {**REFINERY, "directory": "other/"}]})
    with pytest.raises(AdopterConfigError):
        families.families({"migrations": [REFINERY, {**ALEMBIC, "directory": "native/"}]})


def test_changes_read_versions_and_flag_ambiguous_files() -> None:
    def one(path: str, status: str = "added") -> list[families.Change]:
        return families.changes({"filename": path, "status": status}, BOTH)

    (added,) = one("native/migrate/migrations/V9__reading_lists.sql")
    assert (added.family, added.version, added.ambiguous) == ("refinery", 9, False)
    (edited,) = one("native/migrate/migrations/V8__retire.sql", "modified")
    assert edited.version == 8 and edited.ambiguous
    (odd,) = one("native/migrate/migrations/README.md")
    assert odd.version is None and odd.ambiguous
    assert one("scripts/seed.sql") == []
    (alembic,) = one("alembic/versions/123_add_column.py")
    assert alembic.family == "alembic" and not alembic.ambiguous

