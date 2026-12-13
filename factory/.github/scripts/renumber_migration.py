#!/usr/bin/env python3
"""Rename one numbered migration file to a free version, safely.

Workers used to renumber by hand when in-flight PRs claimed the same
version (``baste migrations`` now shows the collision up front). This
helper renames the file, rewrites the exact filename references it can
discover in text files (code constants, ``include_str!`` paths, docs),
lists every file it touches, verifies each version still appears once,
and refuses before changing anything on a reference it cannot rewrite
safely (lockfile, binary, oversized file, or the old name inside a
longer token). It never overwrites a file or edits another migration.

Dry run is the default; pass ``--execute`` to apply. Choose the target
with ``--to N`` or ``--next-free`` (above the disk versions excluding
this file, plus ``--in-flight`` claims or a ``--baste-json`` document).

Fixtures are never hand-edited here: a declared ``fixture_command`` in
``[[migrations]]`` runs on ``--execute``; otherwise the output prints
the next step (run the adopter's documented regeneration command).

Exit codes: 0 applied/planned, 2 usage/config, 3 refused, 4 fixture failed.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import tomllib
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import factory_migration_families as migration_families
from factory_adopter import AdopterConfigError

IGNORED_DIRS = frozenset({
    ".git", ".venv", "venv", "__pycache__", "node_modules", "target", "dist",
    "build", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".tox",
})
LOCKFILES = frozenset(
    {"Cargo.lock", "uv.lock", "poetry.lock", "pnpm-lock.yaml", "yarn.lock", "package-lock.json"}
)
SAFE_SUFFIXES = frozenset({
    ".cjs", ".css", ".html", ".ini", ".cfg", ".js", ".json", ".md", ".mjs",
    ".py", ".rs", ".sh", ".sql", ".toml", ".ts", ".tsx", ".txt", ".yaml", ".yml",
})
MAX_REWRITE_BYTES = 512 * 1024


class Refusal(RuntimeError):
    """The rename cannot be applied safely; nothing was changed."""


class UsageProblem(RuntimeError):
    """The request itself cannot work (bad file, family, or target)."""


@dataclass
class Reference:
    path: str  # repo-relative POSIX path
    replacements: int = 0
    fixture: bool = False


@dataclass
class Plan:
    root: Path
    family: migration_families.Family
    old_path: Path
    new_path: Path
    old_name: str
    new_name: str
    from_version: int
    to_version: int
    directory: Path
    disk_versions: list[int] = field(default_factory=list)
    touched: list[Reference] = field(default_factory=list)
    unsafe: list[str] = field(default_factory=list)
    contents: dict[Path, str] = field(default_factory=dict)
    fixture_command: str = ""

    @property
    def fixture_files(self) -> list[str]:
        return [item.path for item in self.touched if item.fixture]

    def to_dict(self, *, dry_run: bool, status: str, note: str = "") -> dict[str, Any]:
        return {
            "status": status,
            "dry_run": dry_run,
            "family": self.family.name,
            "directory": self.family.directory,
            "old_path": self.old_path.relative_to(self.root).as_posix(),
            "new_path": self.new_path.relative_to(self.root).as_posix(),
            "from_version": self.from_version,
            "to_version": self.to_version,
            "disk_versions": self.disk_versions,
            "touched_files": [
                {"path": item.path, "replacements": item.replacements, "fixture": item.fixture}
                for item in self.touched
            ],
            "fixture_files": self.fixture_files,
            "fixture_command": self.fixture_command or None,
            "fixture_next_step": _fixture_next_step(self.family),
            "unsafe_references": self.unsafe,
            "note": note,
        }


def _fixture_next_step(family: migration_families.Family) -> str:
    if family.fixture_command:
        return f"fixture_command declared for {family.name}: {family.fixture_command!r}"
    return (
        f"No fixture_command is declared for family {family.name!r} in "
        "[[migrations]] (.rotisserie/config.toml); run the adopter's documented "
        "fixture-regeneration command for this family next and commit its "
        "result. Do not hand-edit fixtures. Declare fixture_command in the "
        "family table to let this helper run it."
    )


def _load_families(root: Path) -> tuple[migration_families.Family, ...]:
    config_path = root / ".rotisserie" / "config.toml"
    config: dict[str, Any] = {}
    if config_path.is_file():
        try:
            with config_path.open("rb") as handle:
                config = tomllib.load(handle)
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise UsageProblem(f"cannot read {config_path}: {exc}") from None
    try:
        return migration_families.families(config)
    except AdopterConfigError as exc:
        raise UsageProblem(str(exc)) from None


def _resolve(root: Path, given: str) -> Path:
    candidate = Path(given)
    if not candidate.is_absolute():
        candidate = root / candidate
    resolved = candidate.resolve()
    if not resolved.is_relative_to(root):
        raise UsageProblem(f"{given!r} is outside the repository root {root}")
    if not resolved.is_file():
        raise UsageProblem(f"migration file not found: {resolved.relative_to(root).as_posix()}")
    return resolved


def _family_for(
    families: Iterable[migration_families.Family], rel: str
) -> migration_families.Family:
    for family in families:
        if family.owns(rel):
            return family
    declared = ", ".join(f"{item.name} at {item.directory}" for item in families)
    raise UsageProblem(f"{rel} is not under any declared migration family ({declared})")


def _disk_versions(family: migration_families.Family, directory: Path) -> dict[int, Path]:
    """Version -> path for one migration directory; duplicates refuse."""
    found: dict[int, Path] = {}
    for entry in sorted(directory.iterdir(), key=lambda item: item.name):
        if not entry.is_file() or family.version is None:
            continue
        match = family.version.fullmatch(entry.name)
        digits = match.group("version") if match else ""
        if not digits.isdigit():
            continue
        version = int(digits)
        if version in found:
            raise Refusal(
                f"{directory} already holds version {version} twice "
                f"({found[version].name}, {entry.name}); renumbering cannot verify "
                "uniqueness until that is fixed by hand"
            )
        found[version] = entry
    return found


def _in_flight(values: Sequence[str], baste_json: str | None, family_name: str) -> set[int]:
    found: set[int] = set()
    for chunk in values:
        for part in chunk.split(","):
            part = part.strip()
            if not part:
                continue
            if not part.isdigit():
                raise UsageProblem(f"--in-flight takes version numbers, not {part!r}")
            found.add(int(part))
    if baste_json:
        try:
            document = json.loads(Path(baste_json).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise UsageProblem(f"cannot read --baste-json {baste_json}: {exc}") from None
        found.update(_baste_versions(document, family_name))
    return found


def _baste_versions(document: object, family_name: str) -> set[int]:
    report = document if isinstance(document, dict) else {}
    found: set[int] = set()
    for family in report.get("families") or []:
        if isinstance(family, dict) and family.get("name") == family_name:
            found.update(
                version
                for version in family.get("main_versions") or []
                if isinstance(version, int) and not isinstance(version, bool)
            )
    for pull in report.get("pulls") or []:
        if not isinstance(pull, dict):
            continue
        for claim in pull.get("files") or []:
            if (
                isinstance(claim, dict)
                and claim.get("family") == family_name
                and claim.get("status") == "added"
                and isinstance(claim.get("version"), int)
            ):
                found.add(int(claim["version"]))
    return found


def _scan_references(plan: Plan, root: Path) -> None:
    old_name = plan.old_name
    stem = old_name.rsplit(".", 1)[0]
    # A path separator before the name is the usual include_str! shape, so
    # it stays a safe occurrence; a longer token around the name refuses.
    safe = re.compile(r"(?<![A-Za-z0-9_.\-])" + re.escape(old_name) + r"(?![A-Za-z0-9_.\-/])")
    needle = old_name.encode()
    old_rel = plan.old_path.relative_to(root).as_posix()
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(name for name in dirnames if name not in IGNORED_DIRS)
        for filename in sorted(filenames):
            path = Path(dirpath) / filename
            rel = path.relative_to(root).as_posix()
            if rel == old_rel or rel.startswith(plan.family.directory):
                continue
            raw = path.read_bytes()
            if needle not in raw:
                continue
            if filename in LOCKFILES:
                plan.unsafe.append(f"{rel}: lockfile; update it with its own tool, not by hand")
                continue
            if len(raw) > MAX_REWRITE_BYTES:
                plan.unsafe.append(f"{rel}: over {MAX_REWRITE_BYTES} bytes; too large to rewrite")
                continue
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                plan.unsafe.append(f"{rel}: not UTF-8 text; cannot rewrite safely")
                continue
            if "\x00" in text:
                plan.unsafe.append(f"{rel}: contains NUL bytes; cannot rewrite safely")
                continue
            if path.suffix not in SAFE_SUFFIXES:
                plan.unsafe.append(
                    f"{rel}: suffix {path.suffix or '(none)'!r} is not a known text type"
                )
                continue
            rewritten, count = safe.subn(plan.new_name, text)
            remainder = safe.sub("", text)
            if stem in remainder:
                plan.unsafe.append(
                    f"{rel}: {stem!r} also appears without the exact file name; "
                    "refusing to guess which references to rewrite"
                )
                continue
            if count:
                fixture = any("fixture" in part.lower() for part in Path(rel).parts)
                plan.touched.append(Reference(rel, count, fixture))
                plan.contents[path] = rewritten


def plan_renumber(
    root: Path,
    given: str,
    *,
    to_version: int | None = None,
    next_free: bool = False,
    in_flight: Sequence[str] = (),
    baste_json: str | None = None,
) -> Plan:
    root = root.resolve()
    families = _load_families(root)
    old_path = _resolve(root, given)
    rel = old_path.relative_to(root).as_posix()
    family = _family_for(families, rel)
    if family.version is None:
        raise UsageProblem(f"family {family.name!r} has no ordered version pattern; declare [[migrations]] with one")
    match = family.version.fullmatch(old_path.name)
    digits = match.group("version") if match else ""
    if not digits.isdigit():
        raise UsageProblem(f"{old_path.name} does not match the {family.name} version pattern {family.version.pattern}; refusing to guess")
    from_version = int(digits)
    directory = old_path.parent
    if directory.resolve() != (root / family.directory.rstrip("/")).resolve():
        raise UsageProblem(f"{rel} is not directly inside {family.directory}")
    disk = _disk_versions(family, directory)
    others = {version for version, path in disk.items() if path != old_path}
    claimed_elsewhere = _in_flight(in_flight, baste_json, family.name)
    if next_free:
        to_version = max(others | claimed_elsewhere, default=0) + 1
    if to_version is None or to_version < 1:
        raise UsageProblem("give --to VERSION or --next-free")
    if to_version == from_version:
        raise Refusal(f"{old_path.name} is already version {from_version}; nothing to renumber")
    if to_version in others:
        holder = next(path.name for version, path in disk.items() if version == to_version)
        raise Refusal(
            f"version {to_version} already exists in {family.directory} as {holder}; "
            "refusing to overwrite it"
        )
    if family.increasing and others and to_version <= max(others):
        raise Refusal(
            f"family {family.name!r} is increasing and version {to_version} is not above "
            f"the directory's version {max(others)}; the merge gate would reject it"
        )
    width = len(digits) if digits.startswith("0") and len(digits) > 1 else 0
    replacement = str(to_version).zfill(width) if width else str(to_version)
    start, end = match.span("version")
    new_name = old_path.name[:start] + replacement + old_path.name[end:]
    plan = Plan(
        root=root,
        family=family,
        old_path=old_path,
        new_path=directory / new_name,
        old_name=old_path.name,
        new_name=new_name,
        from_version=from_version,
        to_version=to_version,
        directory=directory,
        disk_versions=sorted(disk),
        fixture_command=family.fixture_command,
    )
    if plan.new_path.exists():
        raise Refusal(f"target already exists: {plan.new_path.relative_to(root).as_posix()}")
    _scan_references(plan, root)
    return plan


def _verify(plan: Plan) -> list[int]:
    disk = _disk_versions(plan.family, plan.directory)
    if plan.to_version not in disk:
        raise RuntimeError(
            f"verification failed: version {plan.to_version} is missing after rename"
        )
    if plan.old_path.exists():
        raise RuntimeError("verification failed: the old file still exists after rename")
    return sorted(disk)


def apply_plan(plan: Plan, *, run_fixture: bool = True) -> None:
    """Rename, rewrite references, verify; roll everything back on failure."""
    backups = {path: path.read_text(encoding="utf-8") for path in plan.contents}
    plan.old_path.rename(plan.new_path)
    written: list[Path] = []
    try:
        for path, text in sorted(plan.contents.items()):
            path.write_text(text, encoding="utf-8")
            written.append(path)
        _verify(plan)
    except (OSError, RuntimeError, Refusal) as exc:
        for path in written:
            path.write_text(backups[path], encoding="utf-8")
        plan.new_path.rename(plan.old_path)
        raise RuntimeError(f"{exc}; rename and reference updates rolled back") from None
    if run_fixture and plan.fixture_command:
        argv = shlex.split(plan.fixture_command)
        if not argv:
            return
        completed = subprocess.run(argv, cwd=plan.root, check=False)
        if completed.returncode != 0:
            raise RuntimeError(
                f"fixture_command failed ({completed.returncode}): {plan.fixture_command!r}; "
                "the rename and reference updates are already applied - fix the command, "
                "rerun it, and commit the regenerated fixtures"
            )


def _render(plan: Plan, *, dry_run: bool, status: str, note: str = "") -> str:
    lines = [
        f"{'Would rename' if dry_run else 'Renamed'}: "
        f"{plan.old_path.relative_to(plan.root).as_posix()} -> "
        f"{plan.new_path.relative_to(plan.root).as_posix()} "
        f"(version {plan.from_version} -> {plan.to_version}, family {plan.family.name})"
    ]
    for item in plan.touched:
        tag = " [fixture]" if item.fixture else ""
        lines.append(f"  {'would update' if dry_run else 'updated'} {item.path} ({item.replacements}){tag}")
    for problem in plan.unsafe:
        lines.append(f"  REFUSING: {problem}")
    if plan.fixture_command:
        lines.append(
            f"  fixture_command: {plan.fixture_command!r} "
            + ("(would run on --execute)" if dry_run else "(ran)")
        )
    else:
        lines.append(f"  next: {_fixture_next_step(plan.family)}")
    lines.append(f"  directory versions on disk: {', '.join(map(str, plan.disk_versions)) or 'none'}")
    if note:
        lines.append(f"  {note}")
    if dry_run and not plan.unsafe:
        lines.append("Dry run: nothing was changed. Re-run with --execute to apply.")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("file", help="migration file to renumber (path under the repository)")
    parser.add_argument("--root", default=".", help="repository root (default: current directory)")
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--to", type=int, dest="to_version", help="target version number")
    target.add_argument("--next-free", action="store_true", help="allocate above disk + in-flight")
    parser.add_argument("--in-flight", action="append", default=[], metavar="VERSIONS",
                        help="versions other in-flight PRs claim (repeatable, comma-separated)")
    parser.add_argument("--baste-json",
                        help="a 'baste migrations --json' document to take in-flight claims from")
    parser.add_argument("--execute", action="store_true", help="apply (default is a dry run)")
    parser.add_argument("--dry-run", action="store_true", help="show the plan; change nothing")
    parser.add_argument("--json", action="store_true", help="print one JSON document")
    args = parser.parse_args(argv)
    dry_run = not args.execute or args.dry_run
    if args.execute and args.dry_run:
        parser.error("--execute and --dry-run disagree; pass only one")
    try:
        plan = plan_renumber(
            Path(args.root),
            args.file,
            to_version=args.to_version,
            next_free=args.next_free,
            in_flight=args.in_flight,
            baste_json=args.baste_json,
        )
    except UsageProblem as exc:
        return _fail(str(exc), args.json, code=2)
    except Refusal as exc:
        return _fail(str(exc), args.json, code=3)
    if plan.unsafe:
        detail = "unsafe references found; nothing was changed"
        if args.json:
            print(json.dumps(plan.to_dict(dry_run=dry_run, status="refused", note=detail)))
        else:
            print(_render(plan, dry_run=dry_run, status="refused", note=detail))
        return 3
    if dry_run:
        lines = _render(plan, dry_run=True, status="planned")
        print(json.dumps(plan.to_dict(dry_run=True, status="planned")) if args.json else lines)
        return 0
    try:
        apply_plan(plan)
    except Refusal as exc:
        return _fail(str(exc), args.json, code=3, plan=plan, dry_run=False)
    except RuntimeError as exc:
        return _fail(str(exc), args.json, code=4, plan=plan, dry_run=False)
    plan.disk_versions = sorted(_disk_versions(plan.family, plan.directory))
    if args.json:
        print(json.dumps(plan.to_dict(dry_run=False, status="applied")))
    else:
        print(_render(plan, dry_run=False, status="applied"))
    return 0


def _fail(
    message: str,
    as_json: bool,
    *,
    code: int,
    plan: Plan | None = None,
    dry_run: bool = True,
) -> int:
    if as_json:
        payload: dict[str, Any] = {"status": "refused" if code == 3 else "error", "error": message}
        if plan is not None:
            payload.update(plan.to_dict(dry_run=dry_run, status=payload["status"], note=message))
        print(json.dumps(payload))
    else:
        print(f"renumber_migration: {message}", file=sys.stderr)
    return code


if __name__ == "__main__":
    with __import__("contextlib").suppress(ImportError):
        __import__("factory_crash").install()
    raise SystemExit(main())
