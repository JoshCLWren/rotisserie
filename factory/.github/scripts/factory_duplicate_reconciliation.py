"""Read evidence only for same-issue candidates; never infer duplicates from labels or authors."""

from __future__ import annotations

import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from factory_duplicate_evidence import SHA, Scope, competes, scope
from factory_duplicate_pr_selection import select
from factory_work_policy_base import agent_hold, labels_of, owner_of

Read = Callable[[str], Any]


def revision(row: Mapping[str, Any], side: str) -> str:
    ref = row.get(side)
    value = ref.get("sha") if isinstance(ref, Mapping) else row.get(f"{side}RefOid")
    return value if isinstance(value, str) and SHA.fullmatch(value) else ""


def protected(row: Mapping[str, Any]) -> bool:
    names = labels_of(dict(row))
    return bool(agent_hold(names) or "factory:claimed" in names
                or owner_of(names) not in (None, "factory:unowned"))


@dataclass(frozen=True)
class Rival:
    issue: int
    keeper: int
    reason: str


def decisions(
    rows: Sequence[Mapping[str, Any]], groups: Mapping[int, list[int]], read: Read,
    unknown: set[int] | None = None,
) -> dict[int, Rival]:
    indexed = {int(row["number"]): row for row in rows if row.get("number")}
    result = {}
    incomplete = unknown if unknown is not None else set()
    for issue, numbers in groups.items():
        if len(numbers) < 2:
            continue
        try:
            data = read(f"issues/{issue}")
            text = data.get("body") if isinstance(data, Mapping) else None
            if not isinstance(text, str) or not text.strip():
                incomplete.update(numbers)
                continue
            evidence: dict[int, Scope] = {}
            targets: dict[int, str] = {}
            for n in numbers:
                row = indexed[n]
                head, base = revision(row, "head"), revision(row, "base")
                if not head:
                    continue
                target = row.get("base")
                name = target.get("ref") if isinstance(target, Mapping) else row.get("baseRefName")
                if not base or not name:
                    live = read(f"pulls/{n}")
                    if not isinstance(live, Mapping) or revision(live, "head") != head:
                        continue
                    if live.get("body") != row.get("body") or live.get("state") != "open":
                        continue
                    base = revision(live, "base")
                    target = live.get("base")
                    name = target.get("ref") if isinstance(target, Mapping) else ""
                if not base or not isinstance(name, str) or not name:
                    continue
                comparison = read(f"compare/{base}...{head}?per_page=1")
                item = scope(str(row.get("body") or ""), text, comparison)
                if item is not None:
                    evidence[n], targets[n] = item, name
        except (ValueError, RuntimeError, OSError, subprocess.SubprocessError):
            incomplete.update(numbers)
            # No reliable scope proof: no action. Never interrupt unrelated groups.
            continue
        if set(evidence) != set(numbers):
            incomplete.update(numbers)
        remaining = set(evidence)
        while len(remaining) > 1:
            # Label/comment writes change updated_at. They must not reverse the keeper.
            chosen = select((indexed[n] for n in remaining), issue, by_creation=True)
            kept = chosen.picked
            remaining.remove(kept)
            for n in sorted(remaining):
                if targets[n] == targets[kept] and competes(evidence[kept], evidence[n]):
                    result[n] = Rival(issue, kept, "lease priority, then newest PR creation")
                    remaining.remove(n)
    return result
