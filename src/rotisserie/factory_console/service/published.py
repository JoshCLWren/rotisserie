"""Read a published status file through the GitHub raw media type.

The contents API returns ``encoding: "none"`` and empty ``content`` for files
over 1 MB. Asking for the raw media type returns the file itself, so every
reader of a published status file gets the whole file at any size.
"""

from __future__ import annotations

from collections.abc import Mapping

from rotisserie.factory_console.github import JSON, GitHub

RAW_MEDIA_TYPE = "application/vnd.github.raw+json"


def read_raw_json(github: GitHub, path: str) -> JSON:
    """Read a published JSON file, repo-relative or a full ``repos/...`` path."""
    headers: Mapping[str, str] = {"Accept": RAW_MEDIA_TYPE}
    if path.startswith("repos/"):
        return github.api(path, headers=headers)
    return github.repo_api(path, headers=headers)
