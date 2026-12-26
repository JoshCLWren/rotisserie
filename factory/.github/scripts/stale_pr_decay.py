#!/usr/bin/env python3
"""Name the open pull requests that are too old and must be re-aged.

The owner's limit is flat: 12 hours since the pull request opened. It does not
follow how long pull requests normally take, because a slow week would then hide
the old work that the limit exists to find. Labels and branch names do not
matter either: every open pull request counts.

This module only reads. ``factory_re_age`` decides which of these pull requests
must be left alone (approved, held by a worker, on hold, draft, manual-only).
"""

from __future__ import annotations

import json
import subprocess
import time
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any, cast

import factory_crash
from factory_adopter import repository

REPO = repository()
AGE_LIMIT_SECONDS = 12 * 3600


def age_seconds(pr: Mapping[str, Any], now_epoch: int) -> int:
    """Seconds since the pull request opened; pushes and comments do not reset it."""
    opened = datetime.fromisoformat(str(pr["createdAt"]).replace("Z", "+00:00"))
    return max(0, now_epoch - int(opened.timestamp()))


def list_open_prs() -> list[dict[str, Any]]:
    """Every open pull request of the repository."""
    command = ["gh", "pr", "list", "--repo", REPO, "--state", "open", "--limit", "500"]
    command += ["--json", "number,createdAt"]
    try:
        proc = factory_crash.gh_with_retry(
            command,
            lambda: subprocess.run(
                command, text=True, capture_output=True, check=False, timeout=120
            ),
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("gh pr list timed out") from exc
    if proc.returncode:
        raise RuntimeError(f"gh pr list failed ({proc.returncode}): {proc.stderr.strip()}")
    return cast(list[dict[str, Any]], json.loads(proc.stdout))


def stale_prs(
    prs: Iterable[Mapping[str, Any]] | None = None, now_epoch: int | None = None
) -> list[dict[str, Any]]:
    """Open pull requests past the age limit, oldest first."""
    now = int(time.time()) if now_epoch is None else now_epoch
    rows = [
        {"pr": int(pr["number"]), "status": "stale-preserved", "age_seconds": age_seconds(pr, now)}
        for pr in (list_open_prs() if prs is None else prs)
    ]
    old = [row for row in rows if cast(int, row["age_seconds"]) > AGE_LIMIT_SECONDS]
    return sorted(old, key=lambda row: cast(int, row["age_seconds"]), reverse=True)
