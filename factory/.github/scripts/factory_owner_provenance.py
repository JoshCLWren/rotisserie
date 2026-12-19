"""Evidence required before an unlinked PR can use the personal-owner exception."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from typing import Any


_AGENT_MARKER = re.compile(r"(?im)^[ \t]*(?:model|worker|authoring[- ]session):[ \t]*\S")
_AGENT_BRANCHES = ("factory/", "agent/", "dot/", "cursor/", "freebuff/")


def manual_owner_pr(
    pr: Mapping[str, Any], repo: str,
    load_provenance: Callable[[], Mapping[str, Any] | None] | None = None,
) -> bool:
    """A shared login alone proves nothing. Fail closed on absent or partial provenance."""
    owner = repo.partition("/")[0].casefold()
    author = pr.get("author")
    if not owner or not isinstance(author, Mapping) or str(author.get("login")).casefold() != owner:
        return False
    if str(pr.get("headRefName") or "").startswith(_AGENT_BRANCHES):
        return False
    if _AGENT_MARKER.search(str(pr.get("body") or "")):
        return False
    labels = pr.get("labels")
    if not isinstance(labels, list):
        return False
    for label in labels:
        name = label.get("name") if isinstance(label, Mapping) else label
        if not isinstance(name, str) or name.startswith(("via:", "agent:")):
            return False

    # gh caps the commits connection at 100. A truncated history cannot
    # establish the exception. Author and trailer data must both be present.
    commits = pr.get("commits")
    if commits is None and load_provenance and pr.get("headRefOid"):
        evidence = load_provenance()
        if not evidence or evidence.get("headRefOid") != pr["headRefOid"]:
            return False
        commits = evidence.get("commits")
    if not isinstance(commits, list) or not 0 < len(commits) < 100:
        return False
    for commit in commits:
        if not isinstance(commit, Mapping):
            return False
        headline, body = commit.get("messageHeadline"), commit.get("messageBody")
        if not isinstance(headline, str) or not isinstance(body, str):
            return False
        if _AGENT_MARKER.search(f"{headline}\n{body}"):
            return False
        authors = commit.get("authors")
        if not isinstance(authors, list) or not authors:
            return False
        for identity in authors:
            if not isinstance(identity, Mapping) or str(identity.get("login")).casefold() != owner:
                return False
    return True
