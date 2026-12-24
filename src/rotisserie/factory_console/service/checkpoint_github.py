"""Read-only, complete GitHub inventory for checkpoint retention previews."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from functools import cache

from rotisserie.factory_console.service.checkpoint_retention import (
    Plan,
    plan,
)


class InventoryError(ValueError):
    """The complete facts necessary to authorize this sweep were not available."""


def _object(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise InventoryError("Incomplete GitHub object")
    return value


def _str(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise InventoryError("Missing GitHub string")
    return value


def _rows(data: object) -> Iterator[dict[str, object]]:
    # gh --paginate --slurp returns a list of every REST page, including [[]]
    # for an empty inventory. Non-zero gh exit (even after partial output) raises.
    if not isinstance(data, list) or not data or not all(isinstance(page, list) for page in data):
        raise InventoryError("Incomplete GitHub pagination")
    for page in data:
        for row in page:
            yield _object(row)


def inventory(repo: str, gh: Callable[..., str]) -> Plan:
    root = f"repos/{repo}/"

    def fetch(path: str, *flags: str) -> object:
        return json.loads(gh("api", "--hostname", "github.com", *flags, root + path))

    branches = {}
    for row in _rows(fetch("branches?per_page=100", "--paginate", "--slurp")):
        name = _str(row.get("name"))
        if name in branches:
            raise InventoryError("Duplicate branch while listing pages")
        branches[name] = _str(_object(row.get("commit")).get("sha"))
    open_heads = {
        _str(_object(pr.get("head")).get("ref"))
        for pr in _rows(fetch("pulls?state=open&per_page=100", "--paginate", "--slurp"))
    }

    @cache
    def job(kind: str, number: int) -> str:
        row = _object(fetch(f"{kind}/{number}"))
        if row.get("number") != number or (kind == "issues" and "pull_request" in row):
            raise InventoryError("Cannot match checkpoint to its job")
        return _str(row.get("state"))

    @cache
    def run(number: int) -> str:
        row = _object(fetch(f"actions/runs/{number}"))
        if row.get("id") != number:
            raise InventoryError("Cannot match checkpoint to its run")
        status = _str(row.get("status"))
        origin = _str(_object(row.get("repository")).get("full_name"))
        head = _str(_object(row.get("head_repository")).get("full_name"))
        path = _str(row.get("path")).split("@", 1)[0]
        # Validate the complete run identity before comparing any known values.
        # Missing evidence invalidates the whole inventory, even if another
        # field would prove a run is foreign.
        event = _str(row.get("event"))
        branch = _str(row.get("head_branch"))
        if (
            origin.casefold() != repo.casefold()
            or head.casefold() != repo.casefold()
            or path != ".github/workflows/free-model-factory-entry.yml"
            or event != "workflow_dispatch"
            or branch != "main"
        ):
            return "not-a-trusted-worker-run"
        return status

    return plan(branches, open_heads, job, run)
