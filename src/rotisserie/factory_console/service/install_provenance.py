"""``baste doctor`` row: is this console built from the source it should run?

Every other doctor check asks about the factory. This one asks about the
console itself. A wheel install records its source at build time; an editable
install runs its checkout live, so for those the row reads the checkout's
current HEAD instead of the frozen record. A console built from a checkout left
on an old feature branch showed merged fixes as missing for hours: ``baste
stats`` still hung after the fix merged, because the reinstall rebuilt from the
stale checkout. The check warns (never fails) only on actionable states and
says staleness is unknown when it cannot read the source.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from pathlib import Path

from rotisserie.factory_console import provenance
from rotisserie.factory_console.service.doctor_published import Finding

CHECK = "install provenance"
Git = provenance.Git
run_git = provenance.run_git


def _commits(count: int) -> str:
    return f"{count} commit" if count == 1 else f"{count} commits"


def _unknown(strict: bool, text: str, hint: str = "") -> Finding:
    """An unverifiable install: harmless in full doctor, fatal to a preflight trust decision."""
    return Finding(CHECK, "fail" if strict else "ok", text, hint)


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


def check(
    build: provenance.Build | None,
    now: datetime,
    *,
    git: Git | None = None,
    strict: bool = False,
) -> Finding:
    """Compare what the console runs with its source checkout's origin/main.

    ``strict`` is the preflight verdict: an unknown or warned install is fatal,
    because an agent is about to trust this console's answers.
    """
    query = git or run_git
    if provenance.is_editable():
        finding = _editable(query, strict)
    else:
        finding = _wheel(build, now, query, strict)
    return replace(finding, status="fail") if strict and finding.status == "warn" else finding


def _editable(query: Git, strict: bool) -> Finding:
    """The live-checkout row: an editable install has no meaningful build record."""
    checkout = provenance.editable_checkout()
    if checkout is None:
        return _unknown(
            strict,
            "live editable install, but its checkout is unknown, so staleness is unknown",
            "reinstall the console so its install receipt names the checkout",
        )
    current = provenance.live(checkout, query)
    if current is None:
        return _unknown(
            strict,
            f"live editable install from {checkout}, but git could not read it, "
            "so staleness is unknown",
            f"check the checkout is a git worktree: git -C {checkout} status",
        )
    described = provenance.describe_live(current)
    if current.dirty:
        return Finding(
            CHECK,
            "warn",
            f"{described}; the console runs uncommitted changes",
            f"commit or stash them in {checkout}; no reinstall is needed",
        )
    if current.branch == "HEAD":
        return Finding(
            CHECK,
            "warn",
            f"{described}; the checkout is on a detached HEAD, not on main",
            f"git -C {checkout} checkout main",
        )
    if current.branch != "main":
        return Finding(
            CHECK,
            "warn",
            f"{described}; the checkout is not on main, so merged main fixes may be missing",
            f"git -C {checkout} checkout main",
        )
    main = query(checkout, ("rev-parse", "origin/main"))
    if not main:
        return _unknown(
            strict,
            f"{described}; its origin/main is unreadable, so staleness is unknown",
            f"git -C {checkout} fetch origin",
        )
    distance = _distance(query, checkout, current.revision)
    if distance is None:
        return _unknown(
            strict,
            f"{described}; origin/main is {provenance.short(main)}, so staleness is unknown",
            f"git -C {checkout} status",
        )
    ahead, behind = distance
    if behind:
        return Finding(
            CHECK,
            "warn",
            f"{described}; origin/main ({provenance.short(main)}) has moved {_commits(behind)} "
            "past it, so merged fixes are missing from this console",
            f"git -C {checkout} pull --ff-only; no reinstall is needed",
        )
    if ahead:
        return Finding(
            CHECK,
            "warn",
            f"{described}; it is {_commits(ahead)} ahead of origin/main "
            f"({provenance.short(main)}), so unmerged work is what runs",
            f"push it or drop the local commits in {checkout}; no reinstall is needed",
        )
    return Finding(CHECK, "ok", f"{described}; matches origin/main ({provenance.short(main)})")


def _wheel(build: provenance.Build | None, now: datetime, query: Git, strict: bool) -> Finding:
    """The recorded-build row: a wheel is only as current as the build it came from."""
    if build is None:
        return _unknown(
            strict,
            "no build provenance recorded, so staleness is unknown; this is normal "
            "for a source run and for installs older than the record",
            "reinstall from a checkout on main so this console records its source",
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
        return _unknown(
            strict,
            f"{described}; installed from {source}, staleness unknown",
            "reinstall from a checkout on main to enable this check",
        )
    main = query(checkout, ("rev-parse", "origin/main"))
    if not main:
        return _unknown(
            strict,
            f"{described}; installed from {checkout}, but its origin/main is unreadable, "
            "so staleness is unknown",
            f"git -C {checkout} fetch origin",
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
