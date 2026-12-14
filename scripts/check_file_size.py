#!/usr/bin/env python3
"""Lint: source files stay at or under LIMIT lines, ratcheted from the base ref.

There is no baseline file and no lowering run. The effective cap for a file
that exists on the base ref (default ``origin/main``; override with
``--base-ref`` or ``$FILE_SIZE_BASE_REF``; a branch is compared against its
merge-base with that ref) is ``max(LIMIT, its line count on the base ref)``,
derived at check time from the blobs in the base tree. So an oversized legacy
file may only shrink: growth past its base-ref size fails and must be split,
while a shrink is banked automatically -- the next check derives the lower
cap with nothing to edit, and parallel PRs share no cap record to collide
on. Files new on this branch keep the absolute LIMIT. If no base ref
resolves, the check fails closed rather than silently waiving the ratchet.

The sole code-scoped exception is ``prototype/``: ``prototype/README.md``
documents it as migration evidence, not shipped or runtime code.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LIMIT = 500
PATTERNS = ("*.py", "*.cjs", "*.js", "*.sh")
SUFFIXES = tuple(pattern[1:] for pattern in PATTERNS)
EXCLUDED = ("prototype/",)
DEFAULT_BASE_REFS = ("origin/main", "main")
BASE_REF_ENV = "FILE_SIZE_BASE_REF"


def _line_count(data: bytes) -> int:
    if not data:
        return 0
    return data.count(b"\n") + (0 if data.endswith(b"\n") else 1)


def sizes(root: Path = ROOT) -> dict[str, int]:
    listed = subprocess.run(
        ["git", "ls-files", "-z", *PATTERNS],
        cwd=root,
        capture_output=True,
        check=True,
    ).stdout.split(b"\0")
    found: dict[str, int] = {}
    for raw in listed:
        if not raw:
            continue
        path = raw.decode("utf-8", "surrogateescape")
        if path.startswith(EXCLUDED) or not (root / path).is_file():
            continue
        found[path] = _line_count((root / path).read_bytes())
    return found


def _commit_for_ref(root: Path, ref: str) -> str | None:
    result = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
        cwd=root,
        capture_output=True,
        text=True,
    )
    commit = result.stdout.strip()
    return commit if result.returncode == 0 and commit else None


def resolve_base_ref(root: Path = ROOT, explicit: str | None = None) -> str:
    """Return the first resolvable base ref, or fail closed with instructions."""
    if explicit:
        candidates = [explicit]
    elif os.environ.get(BASE_REF_ENV):
        candidates = [os.environ[BASE_REF_ENV]]
    else:
        candidates = list(DEFAULT_BASE_REFS)
    for candidate in candidates:
        if _commit_for_ref(root, candidate) is not None:
            return candidate
    tried = ", ".join(candidates)
    raise RuntimeError(
        f"cannot derive file-size caps: no base ref resolves (tried {tried}); "
        f"fetch it with `git fetch origin main` (full history) or set "
        f"{BASE_REF_ENV}=<ref> / pass --base-ref <ref>"
    )


def base_commit(root: Path, base_ref: str) -> str:
    """Merge-base of HEAD with the base ref (the ref itself if there is none)."""
    sha = _commit_for_ref(root, base_ref)
    if sha is None:
        raise RuntimeError(f"base ref {base_ref!r} does not resolve to a commit")
    merged = subprocess.run(
        ["git", "merge-base", "HEAD", sha], cwd=root, capture_output=True, text=True
    )
    commit = merged.stdout.strip()
    return commit if merged.returncode == 0 and commit else sha


def base_sizes(root: Path = ROOT, base_ref: str | None = None) -> dict[str, int]:
    """Line count of every matching blob in the base tree, derived from git."""
    commit = base_commit(root, resolve_base_ref(root, base_ref))
    listing = subprocess.run(
        ["git", "ls-tree", "-r", "-z", commit],
        cwd=root,
        capture_output=True,
        check=True,
    ).stdout
    entries: list[tuple[str, str]] = []
    for chunk in listing.split(b"\0"):
        if not chunk:
            continue
        meta, tab, raw_path = chunk.partition(b"\t")
        fields = meta.split()
        if not tab or len(fields) < 3 or fields[1] != b"blob":
            continue
        path = raw_path.decode("utf-8", "surrogateescape")
        if path.startswith(EXCLUDED) or Path(path).suffix not in SUFFIXES:
            continue
        entries.append((path, fields[2].decode("ascii")))
    if not entries:
        return {}
    request = "".join(f"{oid}\n" for _, oid in entries).encode()
    blobs = subprocess.run(
        ["git", "cat-file", "--batch"], cwd=root, input=request, capture_output=True, check=True
    ).stdout
    found: dict[str, int] = {}
    pos = 0
    for path, _oid in entries:
        newline = blobs.find(b"\n", pos)
        if newline < 0:
            raise RuntimeError(f"short git cat-file output while reading {path} on the base ref")
        header = blobs[pos:newline].decode("utf-8", "replace").split()
        pos = newline + 1
        if len(header) < 3 or header[1] == "missing":
            raise RuntimeError(f"base-ref blob for {path} is missing")
        size = int(header[2])
        content = blobs[pos : pos + size]
        if len(content) != size:
            raise RuntimeError(f"short git cat-file output while reading {path} on the base ref")
        pos += size
        if blobs[pos : pos + 1] == b"\n":
            pos += 1
        found[path] = _line_count(content)
    return found


def problems(found: Mapping[str, int], base: Mapping[str, int]) -> list[str]:
    out: list[str] = []
    for path, lines in sorted(found.items()):
        if lines <= LIMIT:
            continue
        recorded = base.get(path)
        if recorded is None:
            out.append(
                f"{path}: {lines} lines, over the {LIMIT}-line limit; split it into smaller files"
            )
        elif lines > recorded:
            allowed = max(LIMIT, recorded)
            out.append(
                f"{path}: {lines} lines, grew past its cap of {allowed} lines "
                f"(size on base ref: {recorded}); split it into smaller files"
            )
    return out


def main(argv: list[str] | None = None, root: Path = ROOT) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--base-ref",
        default=None,
        help=f"base ref to derive caps from (default: ${BASE_REF_ENV} or origin/main, then main)",
    )
    args = parser.parse_args([] if argv is None else argv)
    try:
        bases = base_sizes(root, args.base_ref)
        found = problems(sizes(root), bases)
    except (RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"check_file_size: {exc}", file=sys.stderr)
        return 1
    for line in found:
        print(line, file=sys.stderr)
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
