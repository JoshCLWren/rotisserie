"""Which source this console runs, and whether that source is current.

The wheel build hook (``hatch_build.py``) writes ``build_provenance.json``
beside this module: the git revision, branch, dirty state, build time and the
source checkout a wheel came from. Those values are frozen at build time, which
is correct for a wheel. An editable install runs the checkout's code directly,
so after ``git pull`` the code is current while that record is not. For
editable installs this module reads the live checkout instead, using one
bounded local git query; nothing here touches the network. A source run has no
record and says so instead of guessing. Only ``baste doctor`` compares a
recorded revision with the source checkout's current ``origin/main``; full
doctor never fails the check, while ``--preflight`` treats an unknown or
stale console as untrusted.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib import metadata
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from rotisserie import __version__
from rotisserie.factory_console import ui

RECORD = "build_provenance.json"
INSTALLED_RECORD = f"rotisserie/factory_console/{RECORD}"
DISTRIBUTION = "rotisserie"
UNRECORDED = "built from an unrecorded source (staleness unknown)"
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


@dataclass(frozen=True)
class Build:
    """What the build recorded about its source, before the wheel was assembled."""

    revision: str = ""
    branch: str = ""
    dirty: bool = False
    built_at: datetime | None = None
    source: str = ""
    origin: str = ""


@dataclass(frozen=True)
class Live:
    """An editable checkout's current HEAD, read when it is asked for."""

    revision: str = ""
    branch: str = ""
    dirty: bool = False


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _moment(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def parse(raw: str) -> Build | None:
    """A recorded build, or None for a record this version does not understand."""
    try:
        data: object = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    return Build(
        revision=_text(data.get("revision")),
        branch=_text(data.get("branch")),
        dirty=data.get("dirty") is True,
        built_at=_moment(data.get("built_at")),
        source=_text(data.get("source")),
        origin=_text(data.get("origin")),
    )


def _record_text() -> str | None:
    beside = Path(__file__).with_name(RECORD)
    if beside.is_file():
        return beside.read_text(encoding="utf-8")
    # An editable install resolves this package from the source tree, so the
    # record the build hook force-included lives only in site-packages.
    try:
        distribution = metadata.distribution(DISTRIBUTION)
    except metadata.PackageNotFoundError:
        return None
    installed = Path(str(distribution.locate_file(INSTALLED_RECORD)))
    if not installed.is_file():
        return None
    return installed.read_text(encoding="utf-8")


def load() -> Build | None:
    """The installed build's provenance, or None when it recorded none."""
    raw = _record_text()
    return parse(raw) if raw is not None else None


def short(revision: str) -> str:
    return revision[:7] if revision else "an unknown revision"


def branch_name(branch: str) -> str:
    if not branch:
        return "an unknown branch"
    return "a detached HEAD" if branch == "HEAD" else branch


def state(dirty: bool) -> str:
    return "dirty" if dirty else "clean"


def age(build: Build, now: datetime) -> str:
    if build.built_at is None:
        return "at an unknown time"
    return f"{ui.since(build.built_at, now)} ago"


def describe(build: Build | None, now: datetime) -> str:
    """One line naming the revision, branch, dirty state and build age."""
    if build is None:
        return UNRECORDED
    return (
        f"built from {short(build.revision)} on {branch_name(build.branch)}, "
        f"{state(build.dirty)}, {age(build, now)}"
    )


def _live_from_status(output: str) -> Live | None:
    """Parse ``git status --porcelain=v2 --branch``: HEAD, branch and tracked changes."""
    revision = ""
    branch = ""
    dirty = False
    for line in output.splitlines():
        if line.startswith("# branch.oid "):
            revision = line.removeprefix("# branch.oid ").strip()
        elif line.startswith("# branch.head "):
            head = line.removeprefix("# branch.head ").strip()
            branch = "HEAD" if head == "(detached)" else head
        elif line and not line.startswith("#"):
            dirty = True
    if not revision or revision.startswith("("):
        return None
    return Live(revision=revision, branch=branch, dirty=dirty)


def live(checkout: Path, git: Git | None = None) -> Live | None:
    """The checkout's HEAD now, or None when git cannot read it.

    One bounded query reads the revision, branch and dirty state together, so
    ``--version`` stays cheap. Untracked files are ignored, matching the build
    hook: build output is normal, a tracked edit is not.
    """
    query = git or run_git
    output = query(checkout, ("status", "--porcelain=v2", "--branch", "--untracked-files=no"))
    return _live_from_status(output) if output is not None else None


def describe_live(current: Live) -> str:
    """One honest line about an editable install: live HEAD, branch and state."""
    return (
        f"live editable install from {short(current.revision)} on "
        f"{branch_name(current.branch)}, {state(current.dirty)}"
    )


def _direct_url_data() -> dict[str, object] | None:
    try:
        distribution = metadata.distribution(DISTRIBUTION)
    except metadata.PackageNotFoundError:
        return None
    raw = distribution.read_text("direct_url.json")
    if not raw:
        return None
    try:
        data: object = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def _direct_url() -> str:
    data = _direct_url_data()
    return _text(data.get("url")) if data is not None else ""


def is_editable() -> bool:
    """True when pip/uv installed this distribution in editable mode."""
    data = _direct_url_data()
    if data is None:
        return False
    info = data.get("dir_info")
    return isinstance(info, dict) and info.get("editable") is True


def editable_checkout() -> Path | None:
    """The live source checkout an editable install runs, when it names one."""
    if not is_editable():
        return None
    checkout = _file_url_path(_direct_url())
    return checkout if checkout is not None and checkout.is_dir() else None


def _file_url_path(url: str) -> Path | None:
    parsed = urlparse(url)
    if parsed.scheme != "file":
        return None
    return Path(unquote(parsed.path))


def source_text(build: Build) -> str:
    """What the install came from: its checkout path, its remote, or its direct URL."""
    if build.source:
        return build.source
    if build.origin:
        return build.origin
    return _direct_url() or "a built artifact"


def source_path(build: Build) -> Path | None:
    """The source checkout on this machine, when the install's receipt names one."""
    if build.source:
        checkout = Path(build.source)
        if checkout.is_dir():
            return checkout
    direct = _file_url_path(_direct_url())
    return direct if direct is not None and direct.is_dir() else None


def version_text(now: datetime | None = None, *, git: Git | None = None) -> str:
    """The ``--version`` payload: the package version, then what actually runs.

    A wheel prints its recorded build; an editable install prints the live
    checkout instead, because its code changes without a rebuild.
    """
    if is_editable():
        checkout = editable_checkout()
        if checkout is None:
            line = "live editable install, but its checkout is unknown (staleness unknown)"
        else:
            current = live(checkout, git)
            line = (
                describe_live(current)
                if current is not None
                else f"live editable install from {checkout}, but git could not read it "
                "(staleness unknown)"
            )
    else:
        line = describe(load(), now or datetime.now(UTC))
    return f"{__version__}\n{line}"


class VersionAction(argparse.Action):
    """Print the version only when asked.

    Evaluating ``--version`` while building the parser would run a local git
    query on every command, which breaks commands that promise no subprocess,
    such as a dry run.
    """

    def __init__(
        self,
        option_strings: Sequence[str],
        dest: str = argparse.SUPPRESS,
        default: str = argparse.SUPPRESS,
        help: str = "show program's version number and exit",  # noqa: A002 - argparse name
    ) -> None:
        super().__init__(
            option_strings=option_strings, dest=dest, default=default, nargs=0, help=help
        )

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: str | Sequence[Any] | None,
        option_string: str | None = None,
    ) -> None:
        print(f"{parser.prog} {version_text()}", file=sys.stdout)
        parser.exit()
