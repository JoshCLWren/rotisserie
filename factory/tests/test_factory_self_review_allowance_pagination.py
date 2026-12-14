"""The self-review allowance reads controller history strictly."""

from __future__ import annotations

import factory_self_review_allowance as allowance
import pytest

PR = 31


def test_controller_bodies_never_read_a_malformed_page_as_complete() -> None:
    with pytest.raises(ValueError):
        allowance._controller_bodies(lambda path: {"message": "rate limited"}, PR)


def test_controller_bodies_never_read_a_malformed_middle_page_as_complete() -> None:
    full = [
        {"user": {"login": "github-actions[bot]"}, "body": f"marker {number}"}
        for number in range(100)
    ]

    def fetch(path: str) -> object:
        return full if path.endswith("page=1") else {"message": "rate limited"}

    with pytest.raises(ValueError):
        allowance._controller_bodies(fetch, PR)


def test_issue_events_never_read_a_malformed_middle_page_as_complete() -> None:
    full = [{"id": number} for number in range(100)]

    def fetch(path: str) -> object:
        return full if path.endswith("page=1") else {"message": "rate limited"}

    assert allowance.issue_events(fetch, PR) is None


def test_issue_events_never_coerce_a_non_object_row() -> None:
    def fetch(path: str) -> object:
        return [{"id": 2}, "not a row"]

    assert allowance.issue_events(fetch, PR) is None


def test_issue_events_returns_a_proven_complete_history_sorted() -> None:
    def fetch(path: str) -> object:
        return [{"id": 2}, {"id": 1}]

    assert allowance.issue_events(fetch, PR) == [{"id": 1}, {"id": 2}]
