"""Warn when the installed console is behind rotisserie's main tip.

``baste doctor`` compares the install with a local checkout, but everyday
commands stay quiet, so a stale wheel can feed an operator old queue data
without saying so. This check is deliberately cheap and advisory: it caches
the remote ``main`` tip for an hour, or a failed lookup for the same hour,
refreshes early for an install that tip was not fetched for, waits only
seconds for a refresh, writes at most one warning line to stderr, and stays
silent on any failure or when ``BASTE_NO_VERSION_CHECK`` is set.
Provenance itself stays in ``provenance``; this module only adds the
remote-tip comparison.
"""

from __future__ import annotations

import contextlib
import functools
import json
import os
import subprocess
import tempfile
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TextIO

from rotisserie.factory_console import provenance
from rotisserie.factory_console.read_cache import cache_root

REMOTE = "https://github.com/JoshCLWren/rotisserie.git"
REF = "refs/heads/main"
CACHE_FILE = "version-check.json"
CACHE_TTL = 3600
FETCH_TIMEOUT = 3
OPT_OUT = "BASTE_NO_VERSION_CHECK"

Fetcher = Callable[[], str | None]


def _is_revision(value: str) -> bool:
    return len(value) in (40, 64) and all(char in "0123456789abcdef" for char in value)


def fetch_tip() -> str | None:
    """Resolve rotisserie main's tip without credentials; None on any failure."""
    enquiry = dict(os.environ)
    enquiry["GIT_TERMINAL_PROMPT"] = "0"
    try:
        result = subprocess.run(
            ["git", "ls-remote", REMOTE, REF],
            capture_output=True,
            text=True,
            timeout=FETCH_TIMEOUT,
            check=False,
            env=enquiry,
        )
    except OSError, subprocess.SubprocessError:
        return None
    if result.returncode != 0:
        return None
    line = result.stdout.splitlines()[0] if result.stdout.splitlines() else ""
    fields = line.split()
    if len(fields) < 2 or fields[1] != REF:
        return None
    tip = fields[0].strip().lower()
    return tip if _is_revision(tip) else None


def _cache_path(env: Mapping[str, str]) -> Path:
    return cache_root(env) / CACHE_FILE


def _read_tip(path: Path) -> tuple[str | None, float, list[str]] | None:
    try:
        data: object = json.loads(path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None
    if not isinstance(data, dict) or "tip" not in data:
        return None
    tip, checked_at = data["tip"], data.get("checked_at")
    if tip is not None and (not isinstance(tip, str) or not _is_revision(tip)):
        return None
    if not isinstance(checked_at, (int, float)):
        return None
    seen = data.get("seen")
    builds = [str(item) for item in seen] if isinstance(seen, list) else []
    return (tip if isinstance(tip, str) else None), float(checked_at), builds


def _store_tip(path: Path, tip: str | None, checked_at: float, seen: list[str]) -> None:
    temporary = ""
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump({"tip": tip, "checked_at": checked_at, "seen": seen}, stream)
        os.replace(temporary, path)
    except OSError:
        if temporary:
            with contextlib.suppress(OSError):
                os.unlink(temporary)


def opted_out(env: Mapping[str, str]) -> bool:
    return env.get(OPT_OUT, "").strip().lower() in ("1", "true", "yes")


def remote_tip(
    env: Mapping[str, str],
    *,
    now: float | None = None,
    fetch: Fetcher | None = None,
    installed: str | None = None,
    contains: Callable[[str], bool] | None = None,
) -> str | None:
    """The cached remote main tip, refreshing after an hour; None when unknown.

    A failed lookup is cached too, so an offline command does not pay the
    fetch timeout on every invocation. A cached tip that differs from the
    ``installed`` build is believed only if it was compared with that build
    before, or the build already ``contains`` it: a cache written before a
    reinstall says nothing about the new build.
    """
    if opted_out(env):
        return None
    path = _cache_path(env)
    moment = time.time() if now is None else now
    cached = _read_tip(path)
    seen = [installed] if installed else []
    if cached is not None:
        tip, checked_at, builds = cached
        if 0 <= moment - checked_at <= CACHE_TTL and (
            tip is None
            or installed is None
            or tip == installed
            or installed in builds
            or (contains is not None and contains(tip))
        ):
            return tip
        seen += [build for build in builds if build != installed]
    try:
        fetched = (fetch or fetch_tip)()
    except Exception:  # noqa: BLE001 - a failed advisory fetch must stay silent
        fetched = None
    tip = fetched.strip().lower() if isinstance(fetched, str) else ""
    if not _is_revision(tip):
        _store_tip(path, None, moment, [])
        return None
    # Other installs keep their comparison only while the tip has not moved.
    if cached is None or cached[0] != tip:
        seen = [installed] if installed else []
    _store_tip(path, tip, moment, seen)
    return tip


def installed_revision(git: provenance.Git | None = None) -> str | None:
    """The commit this console runs: its recorded wheel build or editable HEAD."""
    if provenance.is_editable():
        checkout = provenance.editable_checkout()
        if checkout is None:
            return None
        current = provenance.live(checkout, git)
        revision = current.revision if current is not None else ""
    else:
        build = provenance.load()
        revision = build.revision if build is not None else ""
    normalized = revision.strip().lower()
    return normalized if _is_revision(normalized) else None


def _contains(installed: str, git: provenance.Git | None) -> Callable[[str], bool]:
    """Whether the build already holds ``tip``, so it is as new or newer.

    Only the source checkout can tell; without one the answer is no.
    """

    @functools.cache
    def check(tip: str) -> bool:
        if provenance.is_editable():
            checkout = provenance.editable_checkout()
        else:
            build = provenance.load()
            checkout = provenance.source_path(build) if build is not None else None
        if checkout is None:
            return False
        query = git or provenance.run_git
        return query(checkout, ("merge-base", "--is-ancestor", tip, installed)) is not None

    return check


def warning_text(installed: str, latest: str) -> str:
    return (
        f"WARNING: baste is stale — built from {provenance.short(installed)}, "
        f"latest is {provenance.short(latest)}. "
        "Run `baste doctor` for update steps; queue data may be outdated."
    )


def warn_if_stale(
    stream: TextIO,
    *,
    env: Mapping[str, str],
    now: float | None = None,
    fetch: Fetcher | None = None,
    git: provenance.Git | None = None,
) -> bool:
    """Write the one-line stale warning to stderr, never failing the command."""
    try:
        if opted_out(env):
            return False
        installed = installed_revision(git)
        if installed is None:
            return False
        contains = _contains(installed, git)
        latest = remote_tip(env, now=now, fetch=fetch, installed=installed, contains=contains)
        if latest is None or latest == installed or contains(latest):
            return False
        stream.write(warning_text(installed, latest) + "\n")
        stream.flush()
    except Exception:  # noqa: BLE001 - a stale-console warning must never break a command
        return False
    return True
