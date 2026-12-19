"""Resolve split work only from the validated split plan and same-repo ledger edges."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import factory_turso_core as core
from factory_libsql import placeholders

LIMIT = 96


@dataclass(frozen=True)
class Outcome:
    state: str
    reason: str


@dataclass
class Transfers:
    duplicate: set[int]
    superseded: set[int]

    def targets(self) -> set[int]:
        return self.duplicate | self.superseded


def graph(repo: str, parent: int, children: Sequence[int]) -> dict[int, Transfers]:
    """A bounded, complete replacement closure. Truncation never proves completion."""
    db = core.store()
    rows = db.read(
        "SELECT dst FROM factory_dep WHERE repo = :r AND src = :p AND kind = 'parent-child'"
        " AND origin IN ('factory','operator') LIMIT :cap",
        {"r": repo, "p": parent, "cap": LIMIT + 1},
    )
    if len(rows) > LIMIT or {int(row["dst"]) for row in rows} != set(children):
        raise ValueError("persisted split identities disagree with parent-child graph")
    found: dict[int, Transfers] = {}
    pending = set(children)
    while pending:
        if len(found) + len(pending) > LIMIT:
            raise ValueError("replacement graph exceeds verification budget")
        ids, params = placeholders("node", sorted(pending))
        rows = db.read(
            "SELECT src,dst,kind FROM factory_dep WHERE repo = :r AND ("
            f"(kind = 'duplicates' AND src IN ({ids}) AND origin IN ('operator','factory')) OR "
            f"(kind = 'supersedes' AND dst IN ({ids}) AND origin = 'operator')) LIMIT :cap",
            {**params, "r": repo, "cap": LIMIT + 1},
        )
        if len(rows) > LIMIT:
            raise ValueError("replacement edges exceed verification budget")
        found.update((n, Transfers(set(), set())) for n in pending)
        for row in rows:
            src, dst = int(row["src"]), int(row["dst"])
            old, new = (src, dst) if row["kind"] == "duplicates" else (dst, src)
            if new == parent:
                raise ValueError(f"#{old} refers back to its own split parent #{parent}")
            targets = found[old].duplicate if row['kind'] == 'duplicates' else found[old].superseded
            targets.add(new)
        pending = {new for n in pending for new in found[n].targets()} - found.keys()
    return found


def resolve(
    owner: str,
    children: Sequence[int],
    edges: Mapping[int, Transfers],
    facts: Mapping[int, Mapping[str, Any]],
) -> Outcome:
    """A duplicate's canonical owner must finish; a transfer never grants parent acceptance."""
    # The documented owner undo is cancellation of the whole split, not one
    # abandoned child. Missing actor evidence or any transfer prevents inference.
    def cancelled(n: int) -> bool:
        row = facts.get(n, {})
        closer = (row.get("closure") or {}).get("nodes") or []
        return (
            row.get("state") == "CLOSED" and row.get("stateReason") == "NOT_PLANNED"
            and not edges[n].targets() and len(closer) == 1
            and ((closer[0] or {}).get("actor") or {}).get("login") == owner
        )

    if children and all(cancelled(n) for n in children):
        return Outcome("cancelled", "owner cancelled all split children; parent left open")

    verified: set[int] = set()

    def walk(n: int, trail: frozenset[int]) -> str:
        if n in trail:
            return f"cycle through replacement #{n}"
        if n in verified:
            return ""
        row = facts.get(n, {})
        if row.get("state") != "CLOSED":
            return f"awaiting #{n}" if row.get("state") == "OPEN" else f"unknown state for #{n}"
        reason = row.get("stateReason")
        if reason == "COMPLETED":
            return ""
        transfers = edges[n]
        if reason == "DUPLICATE" and len(transfers.duplicate) == 1:
            targets = transfers.duplicate
        elif reason == "NOT_PLANNED" and transfers.superseded:
            targets = transfers.superseded
        else:
            return f"#{n} closed {reason or 'without reason'}; no verified transfer or cancellation"
        for other in sorted(targets):
            unresolved = walk(other, trail | {n})
            if unresolved:
                return f"#{n} transfers to #{other}: {unresolved}"
        verified.add(n)
        return ""

    for n in sorted(children, key=lambda n: facts.get(n, {}).get("state") == "OPEN"):
        problem = walk(n, frozenset())
        if problem:
            return Outcome("waiting", problem)
    return Outcome("ready", "split obligations verified; independent parent acceptance remains")


CLOSURE = (
    "closure: timelineItems(last: 1, itemTypes: [CLOSED_EVENT])"
    " { nodes { ... on ClosedEvent { actor { login } } } }"
)


def read_facts(
    graphql: Callable[..., dict[str, Any]], repo: str, numbers: set[int]
) -> dict[int, Mapping[str, Any]]:
    if not numbers:
        return {}
    fields = " ".join(
        f"c{n}: issue(number: {n}) {{ state stateReason {CLOSURE} }}" for n in sorted(numbers)
    )
    owner, name = repo.split("/", 1)
    query = f'query {{ repository(owner: "{owner}", name: "{name}") {{ {fields} }} }}'
    data = graphql(query)
    if data.get("errors"):
        return {}
    snapshot = (data.get("data") or {}).get("repository") or {}
    return {n: snapshot.get(f"c{n}") or {} for n in numbers}
