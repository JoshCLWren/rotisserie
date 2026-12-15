"""Fill the merge state that a REST pull request listing leaves out.

``GET /pulls`` never returns ``mergeable`` or ``mergeable_state``. In trusted
jobs the gh REST shim serves ``gh pr list`` from that endpoint, so without this
every conflicted PR looks merely unknown, its live check waits for CI that a
conflicted head never gets, and merge-conflict repair is never leased.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable, Mapping
from typing import Any

from factory_discovery import canonical_target

KNOWN = {"MERGEABLE", "CONFLICTING"}
# The GraphQL enums canonical_target produces from REST fields: mergeable
# True/False/None and upper(mergeable_state). Anything outside these sets
# is not an answer fill_merge_state may trust; the row falls back to REST.
MERGEABLE_STATES = {"MERGEABLE", "CONFLICTING", "UNKNOWN"}
MERGE_STATE_STATUSES = {
    "BLOCKED", "BEHIND", "CLEAN", "DIRTY", "DRAFT", "HAS_HOOKS", "UNKNOWN", "UNSTABLE",
}
# One aliased GraphQL request per batch, the same unit hydrate uses for bodies.
BATCH_SIZE = 100


def needs_live_state(row: dict[str, Any]) -> bool:
    labels = {str(item.get("name")) for item in row.get("labels") or [] if isinstance(item, dict)}
    factory = any(name == "factory" or name.startswith("factory:") for name in labels)
    return factory and str(row.get("mergeable") or "").upper() not in KNOWN


def graphql_merge_state_reader(
    repo: str, run: Callable[..., Any] | None = None
) -> Callable[[list[int]], dict[int, tuple[str, str]]]:
    """Batch reader answering merge state for many PRs in one GraphQL request.

    Aliases mirror the issue-body batches in factory_discovery.hydrate: one
    ``p<number>`` alias per PR, never a bulk listing. Only complete answers
    (both fields present and in the canonical enums) are returned; a PR the
    response omits, nulls, or garbles is simply absent, and the caller
    falls back to its per-PR REST read for that row.
    """
    owner, _, name = repo.partition('/')
    if not owner or not name:
        raise ValueError(f'merge-state read needs an owner/name repository: {repo!r}')
    caller = run or (lambda command: subprocess.run(
        command, capture_output=True, text=True, check=False, timeout=120))

    def read_batch(numbers: list[int]) -> dict[int, tuple[str, str]]:
        fields = ' '.join(
            f'p{number}:pullRequest(number:{number}){{mergeable mergeStateStatus}}'
            for number in numbers
        )
        query = f'query{{repository(owner:"{owner}",name:"{name}"){{{fields}}}}}'
        proc = caller(['gh', 'api', 'graphql', '-f', f'query={query}'])
        if proc.returncode:
            raise RuntimeError(
                f'gh api graphql merge-state read failed ({proc.returncode}): '
                f'{str(proc.stderr or "").strip()}'
            )
        found = json.loads(proc.stdout or '{}').get('data') or {}
        data = found.get('repository') if isinstance(found, dict) else None
        answers = {}
        for number in numbers:
            value = data.get(f'p{number}') if isinstance(data, dict) else None
            if not isinstance(value, dict):
                continue
            mergeable, status = value.get('mergeable'), value.get('mergeStateStatus')
            if mergeable in MERGEABLE_STATES and status in MERGE_STATE_STATUSES:
                answers[number] = (mergeable, status)
        return answers

    return read_batch


def fill_merge_state(
    rows: list[dict[str, Any]],
    read_pr: Callable[[int], dict[str, Any]],
    read_batch: Callable[[list[int]], Mapping[int, tuple[str, str]]] | None = None,
) -> list[dict[str, Any]]:
    """Return ``rows`` with live merge state on factory PRs the listing left unknown.

    Rows the listing settled pass through untouched. When a batch reader is
    supplied, pending PRs are answered by aliased GraphQL batches (100 per
    request) instead of one REST read each; the answers are the canonical
    strings canonical_target derives from the REST fields, with ``UNKNOWN``
    trusted as the still-computing answer both surfaces give. Every row the
    batch does not answer -- omitted, garbled, or the batch itself failed --
    falls back to the original per-PR REST read, including its per-row
    ``UNKNOWN`` isolation on unreadable reads, so degraded behavior is the
    sequential loop's byte for byte.
    """
    pending = [index for index, row in enumerate(rows) if needs_live_state(row)]
    answers: dict[int, tuple[str, str]] = {}
    if read_batch is not None:
        numbers = list(dict.fromkeys(
            int(rows[index]["number"]) for index in pending
            if type(rows[index].get("number")) is int
            or (isinstance(rows[index].get("number"), str) and str(rows[index]["number"]).isdigit())
        ))
        for start in range(0, len(numbers), BATCH_SIZE):
            try:
                answers.update(read_batch(numbers[start:start + BATCH_SIZE]))
            except Exception:  # a failed batch leaves its rows to REST below
                continue

    def fill(index: int) -> dict[str, Any]:
        row = rows[index]
        try:
            number = int(row["number"])
        except (KeyError, TypeError, ValueError):
            number = None
        answer = answers.get(number) if number is not None else None
        if answer is not None:
            return {**row, "mergeable": answer[0], "mergeStateStatus": answer[1]}
        try:
            live = canonical_target("pr", read_pr(int(row["number"])))
        except (RuntimeError, KeyError, TypeError, ValueError):
            live = {"mergeable": "UNKNOWN", "mergeStateStatus": "UNKNOWN"}
        return {
            **row,
            "mergeable": live["mergeable"],
            "mergeStateStatus": live["mergeStateStatus"],
        }

    filled = list(rows)
    for index in pending:
        filled[index] = fill(index)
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
