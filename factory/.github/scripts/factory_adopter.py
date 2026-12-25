"""Adopter identity for the factory runtime.

The runtime never assumes which repository it serves. The identity comes from
GITHUB_REPOSITORY (always set in Actions) or the adopter's own
.rotisserie/config.toml, located by ROTISSERIE_CONFIG. Comment markers the
factory writes on GitHub start with marker_prefix(), derived from the
repository name, so an adopter's existing markers stay recognizable.
"""

from __future__ import annotations

import json
import os
import re
import tomllib
from functools import cache
from pathlib import Path
from typing import Any

SLUG_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
MARKER_PREFIX_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
LOGIN_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?")
REVIEWER_TOKEN_ENV = "FACTORY_REVIEWER_TOKEN"
WRITER_TOKEN_ENV = "FACTORY_WRITER_TOKEN"


class AdopterConfigError(RuntimeError):
    """The adopter identity could not be determined."""


def config_path() -> Path:
    return Path(os.environ.get("ROTISSERIE_CONFIG") or ".rotisserie/config.toml")


@cache
def load_config(*, contents: bytes | None = None) -> dict[str, Any]:
    """Parse local config, or explicit bytes from an already verified adopter revision."""
    if contents is None:
        path = config_path()
        source = str(path)
        try:
            contents = path.read_bytes()
        except FileNotFoundError:
            return {}
    else:
        source = "selected repository"
    try:
        return tomllib.loads(contents.decode("utf-8"))
    except (UnicodeError, tomllib.TOMLDecodeError) as exc:
        raise AdopterConfigError(f"invalid adopter config {source}: {exc}") from exc


def repository() -> str:
    """Return the adopter repository as OWNER/NAME."""
    slug = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if not slug:
        section = load_config().get("repository") or {}
        owner, name = section.get("owner"), section.get("name")
        if owner and name:
            slug = f"{owner}/{name}"
    if not SLUG_RE.fullmatch(slug):
        raise AdopterConfigError(
            "adopter repository unknown: set GITHUB_REPOSITORY or [repository] owner/name "
            f"in {config_path()}"
        )
    return slug


def marker_prefix(slug: str | None = None) -> str:
    """Return the comment-marker prefix.

    FACTORY_MARKER_PREFIX wins when set; otherwise the repository name,
    lowercased, with each run of other characters replaced by one hyphen.
    The result is always regex- and sed-safe. factory-visibility.cjs mirrors
    this rule.
    """
    override = "" if slug else os.environ.get("FACTORY_MARKER_PREFIX", "").strip()
    if override:
        prefix = override
    else:
        name = (slug or repository()).rsplit("/", 1)[-1]
        prefix = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    if not MARKER_PREFIX_RE.fullmatch(prefix):
        raise AdopterConfigError(f"invalid marker prefix {prefix!r}")
    return prefix


def attempted_deploy_job() -> str:
    """Exact Actions job display name used to identify deployment evidence."""
    section = load_config().get("deploy", {})
    if not isinstance(section, dict):
        raise AdopterConfigError("expected [deploy] to be a table")
    name = section.get("attempted_job", "Migrate Neon and deploy exact main SHA")
    if not isinstance(name, str) or not name.strip() or "\n" in name or "\r" in name:
        raise AdopterConfigError(
            "expected [deploy] attempted_job to be a nonempty single-line string"
        )
    return name


def identities() -> dict[str, str | None]:
    """Writer/reviewer GitHub logins from [identities], distinct when both named."""
    section = load_config().get("identities", {})
    if not isinstance(section, dict):
        raise AdopterConfigError("expected [identities] to be a table")
    out: dict[str, str | None] = {}
    for key in ("writer", "reviewer"):
        value = section.get(key)
        if value is not None and (not isinstance(value, str) or not LOGIN_RE.fullmatch(value)):
            raise AdopterConfigError(f"[identities] {key} must be a GitHub login")
        out[key] = value
    if out["writer"] and out["reviewer"] and out["writer"].lower() == out["reviewer"].lower():
        raise AdopterConfigError("[identities] writer and reviewer must differ")
    return out


def alternate_formal_reviewer(repo: str | None = None) -> str | None:
    """The explicitly opted-in repository owner, bound to this adopter's config.

    Trusted gate processes load the adopter's main-branch config; never infer
    authorization from a PR, its author, owner credentials, or ambient alternate
    environment variables. A different target cannot reuse this adopter's opt-in.
    """
    try:
        current = repository()
        if repo is not None and current.lower() != repo.lower():
            return None
        config = load_config()
    except (AdopterConfigError, OSError):
        return None
    declared = config.get("repository")
    identities_section = config.get("identities")
    if not isinstance(declared, dict) or not isinstance(identities_section, dict):
        return None
    owner, name = declared.get("owner"), declared.get("name")
    if not isinstance(owner, str) or not isinstance(name, str):
        return None
    if f"{owner}/{name}".lower() != current.lower():
        return None
    alternate = identities_section.get("alternate_reviewer")
    if (
        not isinstance(alternate, str)
        or not LOGIN_RE.fullmatch(alternate)
        or alternate.lower() != owner.lower()
    ):
        return None
    return alternate.lower()


def credential_env(kind: str, environ: dict[str, str]) -> dict[str, str]:
    """Environment for one job kind; reviewer token reaches review jobs only.

    Review jobs get the reviewer token as GH_TOKEN and never the writer
    token. Other jobs get the writer token (or the ambient GH_TOKEN) with
    the reviewer token stripped, so implementation cannot post reviews as
    the reviewer. Values are copied, never printed.
    """
    env = dict(environ)
    reviewer = env.pop(REVIEWER_TOKEN_ENV, "")
    writer = env.pop(WRITER_TOKEN_ENV, "")
    env.pop("FACTORY_OWNER_REVIEWER_TOKEN", None)
    if kind == "review":
        if identities()["reviewer"] and not reviewer:
            raise AdopterConfigError(
                f"reviewer identity configured but {REVIEWER_TOKEN_ENV} is absent"
            )
        if reviewer:
            env["GH_TOKEN"] = reviewer
    elif writer:
        env["GH_TOKEN"] = writer
    return env


def reserved_issues() -> frozenset[int]:
    """Issue numbers the factory never claims and never closes ([issues] reserved)."""
    raw = (load_config().get("issues") or {}).get("reserved", [])
    if not isinstance(raw, list) or not all(isinstance(n, int) and n > 0 for n in raw):
        raise AdopterConfigError(f"[issues] reserved in {config_path()} must be issue numbers")
    return frozenset(raw)


def __getattr__(name: str) -> str:
    """Resolve ``from factory_adopter import MARKER_PREFIX`` at the importer's import time."""
    if name == "MARKER_PREFIX":
        return marker_prefix()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


if __name__ == "__main__":
    import sys

    with __import__("contextlib").suppress(ImportError):
        __import__("factory_crash").install()

    commands = {
        "repository": repository,
        "marker-prefix": marker_prefix,
        "reserved-issues": lambda: json.dumps(sorted(reserved_issues())),
    }
    if len(sys.argv) != 2 or sys.argv[1] not in commands:
        raise SystemExit(f"usage: factory_adopter.py {'|'.join(commands)}")
    print(commands[sys.argv[1]]())
