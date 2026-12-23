"""Prove bounded REST collection completeness before returning any records."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

Fetch = Callable[[str], object]
PAGE_SIZE = 100
HISTORY_PAGE_CAP = 30


class IncompleteHistory(ValueError):
    """A paged history could not be proven complete; nothing may be carried from it."""


def _strict_history_page(payload: object, path: str) -> list[dict[str, Any]]:
    """One provably well-formed history page, or :class:`IncompleteHistory`.

    A failed read, an empty body (``None`` / ``""``), an error object, a
    scalar, a non-object row, or an oversized page is an *unreadable* page,
    never a short one: silently treating it as the end of the history could
    hide a later veto and let an approval carry.
    """
    if not isinstance(payload, list):
        raise IncompleteHistory(f"unreadable history page {path}: not a list")
    if len(payload) > PAGE_SIZE:
        raise IncompleteHistory(f"unreadable history page {path}: more than {PAGE_SIZE} rows")
    if any(not isinstance(row, dict) for row in payload):
        raise IncompleteHistory(f"unreadable history page {path}: non-object row")
    return payload


def strict_paged_records(
    fetch: Fetch, resource: str, *, limit: int = HISTORY_PAGE_CAP
) -> list[dict[str, Any]]:
    """Every record for the REST collection, proven complete, or :class:`IncompleteHistory`.

    Completeness is proven only by a short (``< PAGE_SIZE``) well-formed page
    -- the pagination marker -- or, after ``limit`` full pages, by a provably
    empty probe of the next page. The reader never acts on a history it cannot
    prove complete: a failed fetch, an empty body, a malformed first or middle
    page, a missing pagination marker (a full final page with no empty probe),
    a truncated final page, or history past the cap all raise instead of
    returning a partial list.
    """
    if limit < 1:
        raise ValueError("page limit must be positive")
    separator = "&" if "?" in resource else "?"
    rows: list[dict[str, Any]] = []
    for page in range(1, limit + 1):
        path = f"{resource}{separator}per_page={PAGE_SIZE}&page={page}"
        try:
            payload = fetch(path)
        except Exception as exc:  # noqa: BLE001 - a failed read proves nothing
            raise IncompleteHistory(f"unreadable history page {path}: {type(exc).__name__}") from exc
        batch = _strict_history_page(payload, path)
        rows += batch
        if len(batch) < PAGE_SIZE:
            return rows
    probe = f"{resource}{separator}per_page={PAGE_SIZE}&page={limit + 1}"
    try:
        payload = fetch(probe)
    except Exception as exc:  # noqa: BLE001 - a failed read proves nothing
        raise IncompleteHistory(f"unreadable history page {probe}: {type(exc).__name__}") from exc
    if _strict_history_page(payload, probe):
        raise IncompleteHistory(
            f"history continues past the {limit}-page cap at {resource}"
        )
    return rows
