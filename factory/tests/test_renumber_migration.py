"""renumber_migration.py: dry-run default, safe rewrites, refusals, fixture step."""

from __future__ import annotations

import json
import shlex
import sys
from pathlib import Path
from typing import Any

import factory_migration_families as families
import pytest
import renumber_migration as renumber

DIRECTORY = "native/migrate/migrations"
REFINERY = {
    "family": "refinery",
    "directory": f"{DIRECTORY}/",
    "version": r"^V(?P<version>[0-9]+)__[A-Za-z0-9_]+\.sql$",
    "increasing": True,
}


def make_repo(
    tmp_path: Path,
    *,
    fixture_command: str = "",
    extra_versions: tuple[int, ...] = (1, 2),
    config: bool = True,
) -> Path:
    root = tmp_path / "repo"
    migrations_dir = root / DIRECTORY
    migrations_dir.mkdir(parents=True)
    for version in extra_versions:
        (migrations_dir / f"V{version}__step_{version}.sql").write_text(
            f"-- migration {version}\n", encoding="utf-8"
        )
    (migrations_dir / "V9__worker.sql").write_text("-- worker migration\n", encoding="utf-8")
    (root / "src").mkdir()
    (root / "src" / "lib.rs").write_text(
        'let sql = include_str!("../../migrate/migrations/V9__worker.sql");\n'
        f'let full = "{DIRECTORY}/V9__worker.sql";\n',
        encoding="utf-8",
    )
    (root / "docs").mkdir()
    (root / "docs" / "notes.md").write_text("See `V9__worker.sql` for the change.\n", encoding="utf-8")
    # An applied migration mentioning the file is history: never rewritten.
    (migrations_dir / "V2__step_2.sql").write_text(
        "-- supersedes V9__worker.sql later\n", encoding="utf-8"
    )
    if config:
        entry = {**REFINERY, **({"fixture_command": fixture_command} if fixture_command else {})}
        body = "[[migrations]]\n" + "".join(f"{k} = {json.dumps(v)}\n" for k, v in entry.items())
        (root / ".rotisserie").mkdir()
        (root / ".rotisserie" / "config.toml").write_text(body, encoding="utf-8")
    return root


def run(root: Path, *args: str) -> tuple[int, dict[str, Any]]:
    import io
    import contextlib

    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        code = renumber.main(["--root", str(root), *args])
    return code, json.loads(out.getvalue()) if out.getvalue().strip().startswith("{") else {}


def test_dry_run_is_the_default_and_changes_nothing(tmp_path: Path) -> None:
    root = make_repo(tmp_path)
    code, data = run(root, f"{DIRECTORY}/V9__worker.sql", "--to", "10", "--json")
    assert code == 0 and data["status"] == "planned" and data["dry_run"] is True
    assert data["from_version"] == 9 and data["to_version"] == 10
    touched = {row["path"]: row["replacements"] for row in data["touched_files"]}
    assert touched == {"docs/notes.md": 1, "src/lib.rs": 2}
    assert (root / DIRECTORY / "V9__worker.sql").is_file()
    assert "V9__worker.sql" in (root / "src" / "lib.rs").read_text(encoding="utf-8")
    assert data["fixture_command"] is None
    assert "Do not hand-edit fixtures" in data["fixture_next_step"]


def test_execute_renames_rewrites_and_verifies(tmp_path: Path) -> None:
    root = make_repo(tmp_path)
    code, data = run(root, f"{DIRECTORY}/V9__worker.sql", "--to", "10", "--execute", "--json")
    assert code == 0 and data["status"] == "applied"
    assert data["disk_versions"] == [1, 2, 10]
    assert not (root / DIRECTORY / "V9__worker.sql").exists()
    assert (root / DIRECTORY / "V10__worker.sql").read_text(encoding="utf-8").startswith("-- worker")
    assert "V10__worker.sql" in (root / "src" / "lib.rs").read_text(encoding="utf-8")
    assert "V10__worker.sql" in (root / "docs" / "notes.md").read_text(encoding="utf-8")
    # The applied migration in the same directory is untouched.
    assert "V9__worker.sql" in (root / DIRECTORY / "V2__step_2.sql").read_text(encoding="utf-8")


def test_next_free_uses_disk_and_passed_in_flight_versions(tmp_path: Path) -> None:
    root = make_repo(tmp_path)
    code, data = run(
        root,
        f"{DIRECTORY}/V9__worker.sql",
        "--next-free",
        "--in-flight",
        "10,11",
        "--json",
    )
    assert code == 0 and data["to_version"] == 12


def test_next_free_reads_a_baste_migrations_document(tmp_path: Path) -> None:
    root = make_repo(tmp_path)
    document = {
        "families": [{"name": "refinery", "main_versions": [1, 2]}],
        "pulls": [
            {
                "pr": 44,
                "files": [
                    {"family": "refinery", "status": "added", "version": 12},
                    {"family": "refinery", "status": "modified", "version": 99},
                    {"family": "alembic", "status": "added", "version": 50},
                ],
            }
        ],
    }
    baste = tmp_path / "baste.json"
    baste.write_text(json.dumps(document), encoding="utf-8")
    code, data = run(
        root, f"{DIRECTORY}/V9__worker.sql", "--next-free", "--baste-json", str(baste), "--json"
    )
    assert code == 0 and data["to_version"] == 13


def test_verification_failure_rolls_back_rename_and_references(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = make_repo(tmp_path)

    def boom(_plan: object) -> list[int]:
        raise RuntimeError("verification failed: boom")

    monkeypatch.setattr(renumber, "_verify", boom)
    code, data = run(root, f"{DIRECTORY}/V9__worker.sql", "--to", "10", "--execute", "--json")
    assert code == 4
    assert "rolled back" in data["error"]
    assert (root / DIRECTORY / "V9__worker.sql").is_file()
    assert not (root / DIRECTORY / "V10__worker.sql").exists()
    assert "V9__worker.sql" in (root / "src" / "lib.rs").read_text(encoding="utf-8")


def test_refuses_to_overwrite_an_existing_version(tmp_path: Path) -> None:
    root = make_repo(tmp_path)
    code, data = run(root, f"{DIRECTORY}/V9__worker.sql", "--to", "2", "--execute", "--json")
    assert code == 3 and data["status"] == "refused"
    assert "already exists" in data["error"]
    assert (root / DIRECTORY / "V9__worker.sql").is_file()
    assert (root / DIRECTORY / "V2__step_2.sql").read_text(encoding="utf-8").startswith("-- supersedes")


def test_refuses_an_explicit_target_below_an_increasing_top(tmp_path: Path) -> None:
    root = make_repo(tmp_path, extra_versions=(1, 2, 12))
    code, data = run(root, f"{DIRECTORY}/V9__worker.sql", "--to", "5", "--json")
    assert code == 3 and "increasing" in data["error"]


def test_next_free_can_fill_a_gap_and_same_version_is_refused(tmp_path: Path) -> None:
    root = make_repo(tmp_path)
    code, data = run(root, f"{DIRECTORY}/V9__worker.sql", "--next-free", "--json")
    # Disk holds V1, V2 beside the worker's V9, so next-free is V3.
    assert code == 0 and data["to_version"] == 3
    code, data = run(root, f"{DIRECTORY}/V9__worker.sql", "--to", "9", "--json")
    assert code == 3 and "already version 9" in data["error"]


def test_refuses_on_lockfile_and_unexpected_token_references(tmp_path: Path) -> None:
    root = make_repo(tmp_path)
    (root / "Cargo.lock").write_text('name = "V9__worker.sql"\n', encoding="utf-8")
    code, data = run(root, f"{DIRECTORY}/V9__worker.sql", "--to", "10", "--execute", "--json")
    assert code == 3 and data["status"] == "refused"
    assert any("Cargo.lock" in item for item in data["unsafe_references"])
    assert (root / DIRECTORY / "V9__worker.sql").is_file()

    (root / "Cargo.lock").unlink()
    (root / "docs" / "notes.md").write_text("Backup: V9__worker.sql.bak\n", encoding="utf-8")
    code, data = run(root, f"{DIRECTORY}/V9__worker.sql", "--to", "10", "--json")
    assert code == 3
    assert any("docs/notes.md" in item for item in data["unsafe_references"])


def test_fixture_command_runs_on_execute_only_when_declared(tmp_path: Path) -> None:
    command = shlex.join(
        [sys.executable, "-c", "from pathlib import Path; Path('fixture-ran.txt').write_text('ok')"]
    )
    root = make_repo(tmp_path, fixture_command=command)
    target = f"{DIRECTORY}/V9__worker.sql"
    code, data = run(root, target, "--to", "10", "--json")
    assert code == 0 and data["fixture_command"] == command
    assert not (root / "fixture-ran.txt").exists()
    code, data = run(root, target, "--to", "10", "--execute", "--json")
    assert code == 0 and data["status"] == "applied"
    assert (root / "fixture-ran.txt").read_text(encoding="utf-8") == "ok"


def test_no_ordered_family_cannot_be_renumbered(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    (root / "alembic" / "versions").mkdir(parents=True)
    (root / "alembic" / "versions" / "abc123_x.py").write_text("# x\n", encoding="utf-8")
    code, data = run(root, "alembic/versions/abc123_x.py", "--to", "2", "--json")
    assert code == 2 and "no ordered version pattern" in data["error"]


def test_family_fixture_command_is_validated_but_not_in_the_fingerprint() -> None:
    plain = families.families({"migrations": [REFINERY]})
    declared = families.families(
        {"migrations": [{**REFINERY, "fixture_command": "make fixtures"}]}
    )
    assert declared[0].fixture_command == "make fixtures"
    assert families.fingerprint(plain) == families.fingerprint(declared)
    with pytest.raises(families.AdopterConfigError):
        families.families({"migrations": [{**REFINERY, "fixture_command": "  "}]})
