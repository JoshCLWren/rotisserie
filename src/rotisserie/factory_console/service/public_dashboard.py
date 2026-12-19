"""Public factory explorer state for the daily factory report.

The explorer is the owner's GitHub Pages site. Its data is the sanitized
``factory-health/data.json`` that the adopter's quota publisher writes. A
missing, invalid, or old publication is reported as unavailable or stale; it
is never treated as healthy.
"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from datetime import datetime, timedelta

from rotisserie.factory_console.github import (
    JSON,
    GitHub,
    GitHubError,
    Obj,
    integer,
    items,
    obj,
    string,
    timestamp,
)

DATA_PATH = "factory-health/data.json"
STALE_AFTER = timedelta(hours=1)


@dataclass(frozen=True)
class Dashboard:
    """What the daily report says about the public explorer's data."""

    url: str
    status: str
    published_at: datetime | None = None
    age_seconds: int | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "url": self.url,
            "status": self.status,
            "published_at": self.published_at.isoformat() if self.published_at else None,
            "age_seconds": self.age_seconds,
        }


def pages_url(repo: str) -> str:
    """The public explorer URL for the repository's owner."""
    owner = repo.split("/", 1)[0]
    return f"https://{owner.lower()}.github.io/"


def _snapshot(github: GitHub, repo: str) -> Obj | None:
    owner = repo.split("/", 1)[0]
    try:
        fetched = github.api(f"repos/{owner}/{owner}.github.io/contents/{DATA_PATH}")
    except GitHubError:
        return None
    raw = string(obj(fetched), "content")
    if not raw:
        return None
    try:
        decoded: JSON = json.loads(base64.b64decode(raw))
    except ValueError:
        return None
    return obj(decoded)


def _recent(now: datetime, value: datetime | None) -> bool:
    if value is None:
        return False
    age = (now - value).total_seconds()
    return 0 <= age < STALE_AFTER.total_seconds()


def _fresh(now: datetime, published: datetime, snapshot: Obj) -> bool:
    installations = items(snapshot, "installations")
    return (
        bool(installations)
        and _recent(now, published)
        and all(_recent(now, timestamp(row, "observed_at")) for row in installations)
    )


def load(github: GitHub, repo: str, now: datetime) -> Dashboard:
    """Read the sanitized explorer publication and judge its freshness."""
    found = pages_url(repo)
    snapshot = _snapshot(github, repo)
    if snapshot is None or integer(snapshot, "schema_version") != 1:
        return Dashboard(found, "unavailable")
    published = timestamp(snapshot, "published_at")
    if published is None:
        return Dashboard(found, "unavailable")
    age = max(0, int((now - published).total_seconds()))
    status = "fresh" if _fresh(now, published, snapshot) else "stale"
    return Dashboard(found, status, published, age)
