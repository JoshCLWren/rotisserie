"""Find old accepted split handoffs whose exact plan is absent from the store."""

from __future__ import annotations

import os
from datetime import datetime, timedelta
from pathlib import Path

from rotisserie.factory_console import runtime
from rotisserie.factory_console.github import GitHub, Obj, integer
from rotisserie.factory_console.service import splits
from rotisserie.factory_console.service.alerts_model import Alert

KEY_PREFIX = "split-plan:"
UNAVAILABLE_KEY = "split-plan:unavailable"
MAX_PARENTS = 20
PAGE_SIZE = 100
PAGES = 3
AGE = timedelta(hours=1)


class InventoryUnavailable(RuntimeError):
    """An incomplete inventory cannot prove that an accepted plan is absent."""


def _pages(github: GitHub, path: str) -> list[Obj]:
    rows: list[Obj] = []
    separator = "&" if "?" in path else "?"
    for page in range(1, PAGES + 1):
        raw = github.repo_api(f"{path}{separator}per_page={PAGE_SIZE}&page={page}")
        if not isinstance(raw, list) or any(not isinstance(row, dict) for row in raw):
            raise InventoryUnavailable
        rows.extend(row for row in raw if isinstance(row, dict))
        if len(raw) < PAGE_SIZE:
            return rows
    raise InventoryUnavailable


def _accepted(github: GitHub, now: datetime) -> list[int]:
    parents: set[int] = set()
    for label in splits.HOLD_LABELS:
        for row in _pages(github, f"issues?labels={label}&state=open"):
            if "pull_request" in row:
                continue
            number = integer(row, "number")
            if number is None or number < 1:
                raise InventoryUnavailable
            parents.add(number)
    if len(parents) > MAX_PARENTS:
        raise InventoryUnavailable
    if not parents:
        return []
    plans = runtime.module("factory_split_plan")
    cutoff = int((now - AGE).timestamp())
    accepted = []
    for number in sorted(parents):
        record = plans.history(_pages(github, f"issues/{number}/comments"), number)
        if record["done_at"]:
            continue
        if any(
            run["end"] in {"handoff", "store-failed"}
            and int(run["claim_epoch"]) <= int(run["handoff_epoch"]) <= cutoff
            for run in record["runs"]
        ):
            accepted.append(number)
    return accepted


def _stored(repo: str, parents: list[int]) -> set[int]:
    """Read exact trusted plan event keys, without initializing the schema."""
    libsql = runtime.module("factory_libsql")
    identity = runtime.module("factory_split_identity")
    if not libsql.configured():
        raise InventoryUnavailable
    # A read-only check must not create a new SQLite store by opening a missing file.
    if not os.environ.get(libsql.URL_ENV) and not Path(os.environ[libsql.FILE_ENV]).is_file():
        raise InventoryUnavailable
    ids = {f"split:plan:{number}": number for number in parents}
    marks, params = libsql.placeholders("pid", list(ids))
    rows = libsql.connect().read(
        f"SELECT event_id FROM factory_state_events WHERE {identity.PLAN}"
        f" AND event_id IN ({marks})",
        {"repo": repo, **params},
    )
    return {ids[row["event_id"]] for row in rows}


def check(github: GitHub, now: datetime) -> list[Alert]:
    """One alert per verified missing plan; uncertainty is a distinct alert."""
    try:
        parents = _accepted(github, now)
        if not parents:
            return []
        stored = _stored(github.repo, parents)
    except Exception:  # noqa: BLE001 - store/adapter failures cannot prove absence
        return [
            Alert(UNAVAILABLE_KEY, "check-unavailable", "accepted split plan check unavailable")
        ]
    return [
        Alert(
            f"{KEY_PREFIX}{number}",
            "missing-split-plan",
            f"#{number} accepted a split plan at least 1h ago; no trusted plan is stored",
        )
        for number in parents
        if number not in stored
    ]
