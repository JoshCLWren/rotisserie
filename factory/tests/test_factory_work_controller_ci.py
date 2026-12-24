"""The extracted evidence phase fails closed and has no GitHub side effects."""
from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / ".github" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
ci = importlib.import_module("factory_work_controller_ci")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("", "waiting"),
        ("not json", "waiting"),
        ('{}', "waiting"),
        ('[]', "waiting"),
        ('[{"state": 1}]', "waiting"),
        ('[{"state":"FAILURE"},{"state":"QUEUED"}]', "waiting"),
        ('[{"state":"SOME_NEW_STATE"}]', "waiting"),
        ('[{"state":"FAILURE"},{"state":"NEUTRAL"}]', "failed"),
        ('[{"state":"SUCCESS"},{"state":"SKIPPED"}]', "passed"),
    ],
)
def test_required_evidence(text: str, expected: str) -> None:
    assert ci.required_checks_outcome(lambda: text) == expected


@pytest.mark.parametrize(
    ("inventory", "expected"),
    [
        ({"total_count": 0, "check_runs": []}, True),
        ({"total_count": 1, "check_runs": [{"status": "completed"}]}, True),
        ({"total_count": 1, "check_runs": [{"status": "queued"}]}, False),
        ({"total_count": 1, "check_runs": []}, False),
        ({"total_count": 1, "check_runs": [None]}, False),
        (None, False),
    ],
)
def test_conflict_evidence_is_for_exact_valid_head(inventory: object, expected: bool) -> None:
    calls: list[str] = []

    def read(head: str) -> object:
        calls.append(head)
        return inventory

    assert ci.conflicted_head_without_published_ci(
        lambda: {"state": "open", "mergeable": False, "head": {"sha": "a" * 40}}, read
    ) is expected
    assert calls == ["a" * 40]


def test_invalid_head_does_not_query_check_runs() -> None:
    def unexpected(head: str) -> object:
        pytest.fail(f"unexpected check-run read {head}")

    assert ci.conflicted_head_without_published_ci(
        lambda: {"state": "open", "mergeable": False, "head": {"sha": "short"}}, unexpected
    ) is False
