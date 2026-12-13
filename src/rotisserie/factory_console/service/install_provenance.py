"""``baste doctor`` row: was this console built from the source we think it was?

Every other doctor check asks about the factory. This one asks about the
console itself. A console built from a checkout left on an old feature branch
showed merged fixes as missing for hours: ``baste stats`` still hung after the
fix merged, because the reinstall rebuilt from the stale checkout. The check
warns (never fails) when the recorded revision is behind the source checkout's
``origin/main``, or when the source tree was dirty at build. When there is no
source checkout to compare with it says staleness is unknown instead of
guessing.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from rotisserie.factory_console import provenance
from rotisserie.factory_console.service.doctor_published import Finding

CHECK = "install provenance"
GIT_TIMEOUT = 15
Git = Callable[[Path, tuple[str, ...]], str | None]


def run_git(directory: Path, arguments: tuple[str, ...]) -> str | None:
    """One read-only git query; None when git is missing, slow or the answer fails."""
    try:
        result = subprocess.run(
            ["git", "-C", str(directory), *arguments],
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT,
            check=False,
        )
    except OSError:
        return None
    except subprocess.TimeoutExpired:
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def _commits(count: int) -> str:
    return f"{count} commit" if count == 1 else f"{count} commits"


def _distance(git: Git, directory: Path, revision: str) -> tuple[int, int] | None:
    """(ahead, behind) against origin/main, or None when git cannot count them."""
    if not revision:
        return None
    output = git(directory, ("rev-list", "--left-right", "--count", f"{revision}...origin/main"))
    if not output:
        return None
    parts = output.split()
    if len(parts) != 2 or not all(part.isdigit() for part in parts):
        return None
    return int(parts[0]), int(parts[1])


def check(build: provenance.Build | None, now: datetime, *, git: Git | None = None) -> Finding:
    """Compare the installed provenance with the source checkout's origin/main."""
    query = git or run_git
    if build is None:
        return Finding(
            CHECK,
            "ok",
            "no build provenance recorded, so staleness is unknown; this is normal "
            "for a source run and for installs older than the record",
            "baste --version shows the provenance a newer install records",
        )
    described = provenance.describe(build, now)
    source = provenance.source_text(build)
    if build.dirty:
        return Finding(
            CHECK,
            "warn",
            f"{described}; the source tree had uncommitted changes at build, so the "
            "installed console may not match any commit",
            f"commit or discard them in {source}, then reinstall",
        )
    checkout = provenance.source_path(build)
    if checkout is None:
        return Finding(
            CHECK,
            "ok",
            f"{described}; installed from {source}, staleness unknown",
        )
    main = query(checkout, ("rev-parse", "origin/main"))
    if not main:
        return Finding(
            CHECK,
            "ok",
            f"{described}; installed from {checkout}, but its origin/main is unreadable, "
            "so staleness is unknown",
        )
    if build.revision and build.revision == main:
        return Finding(CHECK, "ok", f"{described}; matches origin/main ({provenance.short(main)})")
    distance = _distance(query, checkout, build.revision)
    reinstall = f"update {checkout} to origin/main, then reinstall the tool"
    if distance is None:
        return Finding(
            CHECK,
            "warn",
            f"{described}; origin/main is {provenance.short(main)}, so the installed build "
            "may be stale",
            reinstall,
        )
    ahead, behind = distance
    if behind:
        return Finding(
            CHECK,
            "warn",
            f"{described}; origin/main ({provenance.short(main)}) has moved {_commits(behind)} "
            "past it, so merged fixes are missing from this console",
            reinstall,
        )
    return Finding(
        CHECK,
        "warn",
        f"{described}; it is {_commits(ahead)} ahead of origin/main "
        f"({provenance.short(main)}), so it was built from unmerged work",
        f"install again from origin/main once merged: uv tool install --reinstall {checkout}",
    )
