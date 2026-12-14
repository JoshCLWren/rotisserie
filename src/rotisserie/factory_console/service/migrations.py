"""Read main's migration families and open factory PRs' claims from GitHub.

The pure allocation logic lives in ``migrations_model``; this module owns
the bounded reads: the adopter's ``.rotisserie/config.toml`` and each
family directory on the default branch through the contents API, and the
pulls files endpoint (one page per PR) that other console services
already use. A PR whose files cannot be read is reported in place
instead of failing the whole view. Nothing here writes to GitHub.
"""

from __future__ import annotations

import base64
import time
import tomllib
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor

from rotisserie.factory_console.github import (
    GitHub,
    GitHubError,
    GitHubNotFoundError,
    Obj,
    items,
    label_names,
    obj,
    string,
)
from rotisserie.factory_console.service.migrations_families import (
    CONFIG_PATH,
    DEFAULT_FAMILY,
    Family,
    MigrationsUnavailableError,
    _one_family,
    families_from_config,
)
from rotisserie.factory_console.service.migrations_model import (
    CONTENTS_LIMIT,
    MAX_FILES_PER_PR,
    MAX_OPEN_PRS,
    Claim,
    PullInput,
    analyze,
)

__all__ = [
    "CONFIG_PATH",
    "Claim",
    "Family",
    "MigrationsUnavailableError",
    "PullInput",
    "analyze",
    "families_from_config",
    "read",
]


def _default_branch(github: GitHub) -> tuple[str, str]:
    try:
        branch = string(obj(github.api(f"repos/{github.repo}")), "default_branch")
    except GitHubError as exc:
        return "main", f"Could not read the default branch ({exc}); assuming main."
    return (branch or "main"), ""


def _families(github: GitHub, branch: str) -> tuple[tuple[Family, ...], str]:
    try:
        raw = obj(github.repo_api(f"contents/{CONFIG_PATH}?ref={branch}"))
    except GitHubNotFoundError:
        return (_one_family(DEFAULT_FAMILY, 1),), (
            f"No {CONFIG_PATH} on {branch}; assuming the default alembic family at "
            "alembic/versions/ (no ordered versions). Declare [[migrations]] there "
            "for numbered allocation."
        )
    except GitHubError as exc:
        raise MigrationsUnavailableError(
            f"Could not read {CONFIG_PATH} on {branch}: {exc}"
        ) from None
    blob = string(raw, "content").replace("\n", "")
    try:
        config = tomllib.loads(base64.b64decode(blob).decode("utf-8"))
    except (ValueError, tomllib.TOMLDecodeError) as exc:
        raise MigrationsUnavailableError(
            f"{CONFIG_PATH} on {branch} is not readable TOML: {exc}"
        ) from None
    return families_from_config(config), ""


def _main_names(
    github: GitHub, families: Sequence[Family], branch: str
) -> tuple[dict[str, tuple[str, ...]], frozenset[str], dict[str, str]]:
    names: dict[str, tuple[str, ...]] = {}
    notes: dict[str, str] = {}
    incomplete: set[str] = set()
    for family in families:
        path = family.directory.rstrip("/")
        try:
            rows = items(github.repo_api(f"contents/{path}?ref={branch}"))
        except GitHubNotFoundError:
            names[family.name] = ()
            notes[family.name] = f"No {family.directory} directory on {branch} yet."
            continue
        except GitHubError as exc:
            names[family.name] = ()
            notes[family.name] = f"Could not list {family.directory} on {branch} ({exc})."
            incomplete.add(family.name)
            continue
        if len(rows) >= CONTENTS_LIMIT:
            notes[family.name] = (
                f"{family.directory} has at least {CONTENTS_LIMIT} entries; "
                "the listing may be incomplete, so no next-free version is suggested."
            )
            incomplete.add(family.name)
        names[family.name] = tuple(
            sorted(
                string(row, "name")
                for row in rows
                if string(row, "name") and string(row, "type") in ("", "file")
            )
        )
    return names, frozenset(incomplete), notes


def _claims(github: GitHub, families: Sequence[Family], pull: Obj) -> PullInput:
    number = pull.get("number")
    number = number if isinstance(number, int) and not isinstance(number, bool) else 0
    head = obj(pull.get("head"))
    base = PullInput(number, string(pull, "title"), string(head, "ref"))
    try:
        rows = items(github.repo_api(f"pulls/{number}/files?per_page={MAX_FILES_PER_PR}"))
    except GitHubError as exc:
        return PullInput(
            base.pr,
            base.title,
            base.branch,
            error=f"could not read PR #{number} files ({exc})",
        )
    claims: list[Claim] = []
    for row in rows:
        path = string(row, "filename")
        for family in families:
            if path and family.owns(path):
                filename = path.removeprefix(family.directory)
                claims.append(
                    Claim(family.name, path, string(row, "status"), family.version_of(filename))
                )
    notes: tuple[str, ...] = ()
    if len(rows) >= MAX_FILES_PER_PR:
        notes = (f"Changed-file list limited to the first {MAX_FILES_PER_PR} files.",)
    return PullInput(base.pr, base.title, base.branch, tuple(claims), "", notes)


def _pr_number(row: Obj) -> int:
    value = row.get("number")
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def read(github: GitHub, *, max_prs: int = MAX_OPEN_PRS) -> dict[str, object]:
    """Read main's versions and every open factory PR's migration claims."""
    branch, branch_note = _default_branch(github)
    families, config_note = _families(github, branch)
    main_names, incomplete, listing_notes = _main_names(github, families, branch)
    rows = items(github.repo_api(f"pulls?state=open&per_page={MAX_OPEN_PRS}"))
    notes: list[str] = []
    if branch_note:
        notes.append(branch_note)
    truncated = False
    if len(rows) >= MAX_OPEN_PRS:
        # A full first page may mean exactly MAX_OPEN_PRS open PRs; probe
        # page two (one row) so the scan is only called truncated when
        # more open PRs really exist beyond the scanned page.
        try:
            truncated = bool(items(github.repo_api("pulls?state=open&per_page=1&page=2")))
        except GitHubError:
            truncated = True
    factory = [row for row in rows if "factory" in label_names(row)]
    factory.sort(key=_pr_number)
    if len(factory) > max_prs:
        truncated = True
        notes.append(f"Only the first {max_prs} open factory PRs (by number) were scanned.")
        factory = factory[:max_prs]
    with ThreadPoolExecutor(max_workers=8) as pool:
        pulls = list(pool.map(lambda row: _claims(github, families, row), factory))
    report = analyze(
        families,
        main_names,
        pulls,
        default_branch=branch,
        config_note=config_note,
        incomplete=incomplete,
        listing_notes=listing_notes,
        notes=tuple(notes),
        open_prs=len(factory),
        truncated=truncated,
        now_epoch=int(time.time()),
    )
    return report.to_dict()
