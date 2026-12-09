"""A BLOCKED gate marker with an empty findings record returns the head to review.

The owner's rule: findings decide approve vs repair whenever findings exist. A
first-pass review that prints ``FACTORY_GATE_BLOCKED`` but reports no line
finding and no blocker has nothing to repair, so it is a re-review, never an
approval and never a repair handoff. A ``FACTORY_GATE_NOT_READY`` line alone
keeps today's behavior and still approves on an empty record.
"""

from __future__ import annotations

import factory_review_findings as findings
import factory_review_line_gate as gate
import pytest
from pytest import MonkeyPatch
from tests.test_factory_line_review import (
    FakeGitHub,
    factory_thread,
    item,
    record,
    review,
    wire,
)
from tests.test_factory_review_gate import REVIEWED_HEAD


def test_blocked_marker_with_empty_findings_returns_to_review(
    monkeypatch: MonkeyPatch,
) -> None:
    log = "I cannot approve this.\n" + record() + "\nFACTORY_GATE_BLOCKED\n"
    github = FakeGitHub(threads=[factory_thread(REVIEWED_HEAD)])
    module, transitions, posted = wire(monkeypatch, log, github)
    result = review(module, "approve")
    assert result["status"] == "blocked-marker-empty-findings"
    assert transitions[-1]["pr_stage"] == "factory:review"
    assert all(row.get("pr_stage") != "factory:ready" for row in transitions)
    # No line-anchored review, no approve summary marker, no repair handoff.
    assert github.posted == []
    assert posted[-1]["verdict"] == "not-ready"
    # A re-review is not a crashed run: the worker must not exit 3.
    assert result["status"] not in module.line_gate.FAILURE_STATUSES


def test_blocked_marker_does_not_override_a_blocking_finding(
    monkeypatch: MonkeyPatch,
) -> None:
    log = record(item(11)) + "\nFACTORY_GATE_BLOCKED\n"
    github = FakeGitHub()
    module, transitions, posted = wire(monkeypatch, log, github)
    result = review(module, "approve")
    assert result["status"] == "repair"
    assert transitions[-1]["pr_stage"] == "factory:changes-requested"
    assert [row["line"] for row in github.posted[0]["comments"]] == [11]
    summary = findings.SUMMARY_MARKER_RE.match(github.posted[0]["body"])
    assert summary and summary.group("verdict") == "repair"
    assert "[blocking] app/run.py:11" in str(posted[-1]["excerpt"])


def test_blocked_marker_does_not_override_a_non_line_blocker(
    monkeypatch: MonkeyPatch,
) -> None:
    blocker: dict[str, object] = {
        "reason": "scope-mismatch",
        "body": "Not the dedicated branch",
        "fix": "Re-target",
    }
    log = record(blockers=[blocker]) + "\nFACTORY_GATE_BLOCKED\n"
    github = FakeGitHub()
    module, transitions, _posted = wire(monkeypatch, log, github)
    result = review(module, "approve")
    assert result["status"] == "repair"
    assert transitions[-1]["pr_stage"] == "factory:changes-requested"
    assert summary_marker_verdict(github) == "repair"


@pytest.mark.parametrize(
    ("log", "expected"),
    [
        ("prose\n**FACTORY_GATE_BLOCKED**\n", ["FACTORY_GATE_BLOCKED"]),
        ("prose\n  `FACTORY_GATE_BLOCKED`  \n", ["FACTORY_GATE_BLOCKED"]),
        ("Example:\n```\nFACTORY_GATE_BLOCKED\n```\n", []),
        ("Example:\n```\nFACTORY_GATE_BLOCKED\n", ["FACTORY_GATE_BLOCKED"]),
        ("The protocol says FACTORY_GATE_BLOCKED inline.\n", []),
        (
            "FACTORY_GATE_READY\nmore\nFACTORY_GATE_BLOCKED\n",
            ["FACTORY_GATE_READY", "FACTORY_GATE_BLOCKED"],
        ),
    ],
)
def test_gate_marker_extraction_matches_the_shell_extractor(log: str, expected: list[str]) -> None:
    assert gate.gate_markers(log) == expected


@pytest.mark.parametrize(
    "log",
    [
        "Example:\n```\nFACTORY_GATE_BLOCKED\n```\n" + record(),
        "The protocol says FACTORY_GATE_BLOCKED inline.\n" + record(),
    ],
)
def test_ignored_echo_with_empty_findings_does_not_block(
    monkeypatch: MonkeyPatch, log: str
) -> None:
    github = FakeGitHub(threads=[factory_thread(REVIEWED_HEAD)])
    module, transitions, _posted = wire(monkeypatch, log, github)
    result = review(module, "approve")
    assert result["status"] == "ready"
    assert transitions[-1]["pr_stage"] == "factory:ready"
    assert summary_marker_verdict(github) == "approve"


def test_unpaired_fence_still_hides_no_marker(monkeypatch: MonkeyPatch) -> None:
    # The extractor treats an unpaired fence opener as literal text, so the
    # following bare marker is a real verdict, exactly like the shell lane.
    log = "```\nFACTORY_GATE_BLOCKED\n" + record()
    github = FakeGitHub()
    module, transitions, _posted = wire(monkeypatch, log, github)
    assert review(module, "approve")["status"] == "blocked-marker-empty-findings"
    assert transitions[-1]["pr_stage"] == "factory:review"


def test_not_ready_prose_alone_still_does_not_block(monkeypatch: MonkeyPatch) -> None:
    log = "This PR is wrong.\nFACTORY_GATE_NOT_READY\n" + record()
    github = FakeGitHub(threads=[factory_thread(REVIEWED_HEAD)])
    module, transitions, _posted = wire(monkeypatch, log, github)
    result = review(module, "approve")
    assert result["status"] == "ready"
    assert transitions[-1]["pr_stage"] == "factory:ready"
    assert summary_marker_verdict(github) == "approve"


def summary_marker_verdict(github: FakeGitHub) -> str | None:
    summary = findings.SUMMARY_MARKER_RE.match(github.posted[0]["body"])
    return summary.group("verdict") if summary else None
