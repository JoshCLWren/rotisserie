"""Merge-state fill: batched GraphQL answers, REST fallback, byte identity.

The snapshot step fills merge state for every factory PR the REST listing
left unknown. With a batch reader those rows are answered by aliased
GraphQL requests; every row the batch does not answer falls back to the
original per-PR REST read, so the filled rows match the sequential loop.
"""

from __future__ import annotations

import json
import subprocess
from typing import Any

import factory_pr_merge_state as merge_state
import pytest


def pr_row(number: int, mergeable: str = "UNKNOWN", *, factory: bool = True) -> dict[str, Any]:
    labels = [{"name": "factory"}, {"name": "factory:review"}] if factory else [{"name": "bug"}]
    return {
        "number": number,
        "mergeable": mergeable,
        "mergeStateStatus": "UNKNOWN",
        "labels": labels,
    }


def live_pr(number: int, *, mergeable: bool | None = True) -> dict[str, Any]:
    """A REST pull payload canonical_target turns into the filled values."""
    return {
        "number": number,
        "title": f"PR {number}",
        "state": "open",
        "mergeable": mergeable,
        "mergeable_state": "dirty" if mergeable is False else "blocked" if mergeable else None,
        "head": {"sha": "a" * 40, "ref": f"factory/29-{number}"},
        "base": {"ref": "main", "repo": {"full_name": "acme/widgets"}},
        "user": {"login": "factory[bot]"},
        "draft": False,
    }


def test_batch_answers_fill_without_any_rest_reads() -> None:
    rows = [pr_row(101, "MERGEABLE"), pr_row(102), pr_row(103, factory=False), pr_row(104)]
    batches: list[list[int]] = []

    def read_batch(numbers: list[int]) -> dict[int, tuple[str, str]]:
        batches.append(list(numbers))
        return {102: ("CONFLICTING", "DIRTY"), 104: ("UNKNOWN", "UNKNOWN")}

    def read_pr(number: int) -> dict[str, Any]:
        raise AssertionError("answered rows must not fall back to REST")

    filled = merge_state.fill_merge_state(rows, read_pr, read_batch)

    assert batches == [[102, 104]]
    assert filled[0] is rows[0]
    assert filled[2] is rows[2]
    assert (filled[1]["mergeable"], filled[1]["mergeStateStatus"]) == ("CONFLICTING", "DIRTY")
    assert (filled[3]["mergeable"], filled[3]["mergeStateStatus"]) == ("UNKNOWN", "UNKNOWN")


def test_unanswered_rows_fall_back_to_rest_and_match_sequential() -> None:
    rows = [pr_row(201), pr_row(202), pr_row(203)]
    rest_calls: list[int] = []

    def read_pr(number: int) -> dict[str, Any]:
        rest_calls.append(number)
        if number == 202:
            raise RuntimeError("gh unavailable")
        return live_pr(number, mergeable=number == 201)

    def read_batch(numbers: list[int]) -> dict[int, tuple[str, str]]:
        return {201: ("MERGEABLE", "BLOCKED")}

    filled = merge_state.fill_merge_state(rows, read_pr, read_batch)
    sequential = merge_state.fill_merge_state(rows, read_pr)

    assert json.dumps(filled, sort_keys=True) == json.dumps(sequential, sort_keys=True)
    assert filled[1]["mergeable"] == "UNKNOWN"
    assert rest_calls == [202, 203, 201, 202, 203]


def test_failed_batch_falls_back_wholesale_to_sequential_rest() -> None:
    rows = [pr_row(301), pr_row(302)]

    def read_pr(number: int) -> dict[str, Any]:
        return live_pr(number, mergeable=number != 302)

    def read_batch(numbers: list[int]) -> dict[int, tuple[str, str]]:
        raise RuntimeError("graphql unavailable")

    filled = merge_state.fill_merge_state(rows, read_pr, read_batch)
    sequential = merge_state.fill_merge_state(rows, read_pr)

    assert json.dumps(filled, sort_keys=True) == json.dumps(sequential, sort_keys=True)


def test_batch_chunks_at_one_hundred_numbers() -> None:
    rows = [pr_row(1000 + i) for i in range(205)]
    batches: list[list[int]] = []

    def read_batch(numbers: list[int]) -> dict[int, tuple[str, str]]:
        batches.append(list(numbers))
        return {number: ("MERGEABLE", "CLEAN") for number in numbers}

    def read_pr(number: int) -> dict[str, Any]:
        raise AssertionError("answered rows must not fall back to REST")

    filled = merge_state.fill_merge_state(rows, read_pr, read_batch)

    assert [len(batch) for batch in batches] == [100, 100, 5]
    assert all(row["mergeable"] == "MERGEABLE" for row in filled)


def test_reader_aliases_each_pr_once_and_keeps_only_complete_answers() -> None:
    commands: list[list[str]] = []

    def run(command: list[str]) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        payload = {
            "data": {
                "repository": {
                    "p401": {"mergeable": "CONFLICTING", "mergeStateStatus": "DIRTY"},
                    "p402": None,
                    "p403": {"mergeable": "BOGUS", "mergeStateStatus": "CLEAN"},
                    "p404": {"mergeable": "MERGEABLE"},
                }
            }
        }
        return subprocess.CompletedProcess(command, 0, json.dumps(payload), "")

    read_batch = merge_state.graphql_merge_state_reader("acme/widgets", run=run)

    assert read_batch([401, 402, 403, 404]) == {401: ("CONFLICTING", "DIRTY")}
    assert len(commands) == 1
    query = commands[0][-1]
    for number in (401, 402, 403, 404):
        assert f"p{number}:pullRequest(number:{number})" in query
    assert "mergeable mergeStateStatus" in query


def test_reader_failure_raises_runtime_error_for_fallback() -> None:
    def run(command: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(command, 1, "", "boom")

    read_batch = merge_state.graphql_merge_state_reader("acme/widgets", run=run)

    with pytest.raises(RuntimeError, match="merge-state read failed"):
        read_batch([501])


def test_reader_rejects_a_non_owner_name_repository() -> None:
    with pytest.raises(ValueError, match="owner/name"):
        merge_state.graphql_merge_state_reader("widgets")
