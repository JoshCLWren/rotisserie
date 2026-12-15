"""Fill the merge state that a REST pull request listing leaves out.

``GET /pulls`` never returns ``mergeable`` or ``mergeable_state``. In trusted
jobs the gh REST shim serves ``gh pr list`` from that endpoint, so without this
every conflicted PR looks merely unknown, its live check waits for CI that a
conflicted head never gets, and merge-conflict repair is never leased.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from factory_discovery import bounded_map, canonical_target

KNOWN = {"MERGEABLE", "CONFLICTING"}


def needs_live_state(row: dict[str, Any]) -> bool:
    labels = {str(item.get("name")) for item in row.get("labels") or [] if isinstance(item, dict)}
    factory = any(name == "factory" or name.startswith("factory:") for name in labels)
    return factory and str(row.get("mergeable") or "").upper() not in KNOWN


def fill_merge_state(
    rows: list[dict[str, Any]], read_pr: Callable[[int], dict[str, Any]]
) -> list[dict[str, Any]]:
    """Return ``rows`` with live merge state on factory PRs the listing left unknown.

    Rows the listing settled pass through untouched. The rest are read
    live in parallel (bounded, input-ordered): every read is independent
    and spawns its own gh subprocess, so the filled rows, the per-row
    ``UNKNOWN`` fallback on unreadable reads, and the earliest failure
    on unexpected errors match the sequential loop exactly.
    """
    pending = [index for index, row in enumerate(rows) if needs_live_state(row)]

    def fill(index: int) -> tuple[int, dict[str, Any]]:
        row = rows[index]
        try:
            live = canonical_target("pr", read_pr(int(row["number"])))
        except RuntimeError, KeyError, TypeError, ValueError:
            live = {"mergeable": "UNKNOWN", "mergeStateStatus": "UNKNOWN"}
        return index, {
            **row,
            "mergeable": live["mergeable"],
            "mergeStateStatus": live["mergeStateStatus"],
        }

    filled = list(rows)
    for index, row in bounded_map(fill, pending):
        filled[index] = row
    return filled


def ready_conflict_is_live(candidate: Any, read_pr: Callable[[int], dict[str, Any]]) -> bool:
    """A ready PR is repairable only when both ranked and live state agree."""
    if candidate.stage != "factory:ready" or not candidate.conflicted:
        return False
    try:
        live = read_pr(candidate.number)
        return str(live.get("state") or "").lower() == "open" and (
            live.get("mergeable") is False
            or str(live.get("mergeable_state") or "").upper() == "DIRTY"
        )
    except (RuntimeError, ValueError, TypeError, KeyError):
        return False
