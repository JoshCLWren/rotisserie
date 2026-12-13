"""Which source revision built this console, and how old that build is.

The wheel build hook (``hatch_build.py``) writes ``build_provenance.json``
beside this module: the git revision, branch, dirty state, build time and the
source checkout a wheel came from. A source run has no such file and says so
instead of guessing. Reading it is one small file read; no command runs git.
Only ``baste doctor`` compares the recorded revision with the source
checkout's current ``origin/main``, and it never fails the check.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib import metadata
from pathlib import Path
from urllib.parse import unquote, urlparse

from rotisserie import __version__
from rotisserie.factory_console import ui

RECORD = "build_provenance.json"
INSTALLED_RECORD = f"rotisserie/factory_console/{RECORD}"
DISTRIBUTION = "rotisserie"
UNRECORDED = "built from an unrecorded source (staleness unknown)"


@dataclass(frozen=True)
class Build:
    """What the build recorded about its source, before the wheel was assembled."""

    revision: str = ""
    branch: str = ""
    dirty: bool = False
    built_at: datetime | None = None
    source: str = ""
    origin: str = ""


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


def state(build: Build) -> str:
    return "dirty" if build.dirty else "clean"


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
        f"{state(build)}, {age(build, now)}"
    )


def _direct_url() -> str:
    try:
        distribution = metadata.distribution(DISTRIBUTION)
    except metadata.PackageNotFoundError:
        return ""
    raw = distribution.read_text("direct_url.json")
    if not raw:
        return ""
    try:
        data: object = json.loads(raw)
    except json.JSONDecodeError:
        return ""
    if not isinstance(data, dict):
        return ""
    return _text(data.get("url"))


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


def version_text(now: datetime | None = None) -> str:
    """The ``--version`` payload: the package version, then the provenance line."""
    return f"{__version__}\n{describe(load(), now or datetime.now(UTC))}"
