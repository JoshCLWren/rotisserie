"""Durable split parents are acceptance targets, never fresh implementation offers."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import factory_turso_core as core

# Persisted by the trusted split plan validator, once per repo and parent.
# The exact event id uses the store index; never infer this from issue text.
PLAN = (
    "repo = :repo AND event_type = 'factory_split' AND origin = 'github-actions'"
    " AND detail ->> 'kind' = 'plan'"
)
HOLD = "split parent tracks child obligations; separate acceptance required"
UNKNOWN = "trusted split-parent state unavailable"


def guard(number: int | None) -> tuple[str, dict[str, Any]]:
    if number is None:
        return "1", {}
    return (
        f"NOT EXISTS (SELECT 1 FROM factory_state_events WHERE {PLAN}"
        " AND event_id = :split_id)",
        {"split_id": f"split:plan:{number}"},
    )


def parent_hold(number: int) -> str:
    """Single-target post-merge gate; unconfigured offline tools need no repository lookup."""
    from factory_adopter import repository
    from factory_libsql import configured

    if not configured():
        return UNKNOWN if core.required() else ""
    return str(annotate(repository(), [{"number": number}])[0].get("_split_hold", ""))


def annotate(repo: str, rows: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Project store truth once per batch; never make a caller-supplied flag authoritative."""
    clean = [{k: v for k, v in row.items() if k != "_split_hold"} for row in rows]
    from factory_libsql import configured, placeholders

    if not configured():
        return [dict(row, _split_hold=UNKNOWN) for row in clean] if core.required() else clean
    if not clean:
        return clean

    ids = {f"split:plan:{int(row['number'])}": int(row["number"]) for row in clean}
    found: set[int] = set()
    try:
        keys = list(ids)
        for offset in range(0, len(keys), 400):
            marks, params = placeholders("pid", keys[offset : offset + 400])
            entries = core.store().read(
                f"SELECT event_id FROM factory_state_events WHERE {PLAN} AND event_id IN ({marks})",
                {"repo": repo, **params},
            )
            found.update(ids[row["event_id"]] for row in entries)
    except Exception:  # An unreadable authoritative store cannot grant fresh implementation.
        return [dict(row, _split_hold=UNKNOWN) for row in clean]
    return [dict(row, _split_hold=HOLD) if row["number"] in found else row for row in clean]
