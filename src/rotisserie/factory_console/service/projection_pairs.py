"""Plan issue/PR outside-claim conflicts without changing the ledger."""

from collections.abc import Iterator
from typing import Any

from rotisserie.factory_console import runtime

PAIR_REASON = "one claim covers an issue and its pull request"


def _target_row(rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    return next(
        (
            row
            for row in rows
            if row.get("kind") == "target" and (row.get("external") or row.get("active"))
        ),
        None,
    )


def linked_claim_conflicts(
    items: list[dict[str, Any]], held: dict[int, list[dict[str, Any]]]
) -> Iterator[tuple[int, str, str, str]]:
    """Yield older number, kind, claim ID and reason in the enforcer's order."""
    for item in items:
        if "pull_request" not in item:
            continue
        number = int(item["number"])
        linked = runtime.linked_issue(item)
        if linked is None or linked == number:
            continue
        pair = [
            (number, _target_row(held.get(number) or [])),
            (linked, _target_row(held.get(linked) or [])),
        ]
        if any(row is None or not row.get("external") for _, row in pair):
            continue
        (_, left), (_, right) = pair
        assert left is not None and right is not None
        if left.get("claim_id") == right.get("claim_id"):
            continue
        if str(left.get("client") or "") == str(right.get("client") or ""):
            continue  # the same owner holds both sides
        older, newer = sorted(
            [(number, left), (linked, right)],
            key=lambda entry: (int(entry[1].get("acquired_at") or 0), entry[0]),
        )
        kind = "pr" if older[0] == number else "issue"
        reason = f"{PAIR_REASON}: #{newer[0]} is the newer claim"
        yield older[0], kind, str(older[1]["claim_id"]), reason
