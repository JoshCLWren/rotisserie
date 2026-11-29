"""An issue the migration lane parked goes back to the queue once no open PR links it."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

SCRIPTS = Path(__file__).resolve().parents[1] / ".github" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import factory_migration_lane_orphans as orphans  # noqa: E402

STRANDED = [
    "factory",
    "factory:building",
    "factory:unowned",
    "factory:blocked",
    "factory:migration-wait",
    "ralph-status:blocked",
    "ralph-status:pending",
    "umbrella",
    "backend",
]


def issue(number: int, labels: list[str], **extra: Any) -> dict[str, Any]:
    return {"number": number, "labels": [{"name": name} for name in labels], **extra}


def pull(number: int, closes: int) -> dict[str, Any]:
    return {
        "number": number,
        "head": {"ref": f"factory/{closes}-{number}-work"},
        "body": f"Closes #{closes}",
        "title": "work",
    }


def run(waiting: list[dict[str, Any]], prs: list[dict[str, Any]], *, dry_run: bool = False):
    writes: dict[int, set[str]] = {}
    released = orphans.release_orphaned_waits(
        waiting_issues=waiting,
        open_prs=prs,
        replace_labels=lambda number, labels: writes.__setitem__(number, labels),
        dry_run=dry_run,
    )
    return released, writes


def test_issue_whose_waiting_pr_closed_is_requeued() -> None:
    released, writes = run([issue(3677, STRANDED)], [])

    assert released == [3677]
    assert writes[3677] == {
        "factory",
        "factory:unowned",
        "ralph-status:pending",
        "umbrella",
        "backend",
    }


def test_issue_with_an_open_linked_pr_keeps_waiting() -> None:
    released, writes = run([issue(3035, STRANDED)], [pull(6021, 3035)])

    assert released == [] and writes == {}


def test_issue_held_by_a_worker_is_left_alone() -> None:
    owned = [name for name in STRANDED if name != "factory:unowned"] + ["factory:1004230852000"]

    released, writes = run([issue(3677, owned)], [])

    assert released == [] and writes == {}


def test_pull_request_rows_are_not_issues() -> None:
    released, writes = run([issue(6006, STRANDED, pull_request={"url": "x"})], [])

    assert released == [] and writes == {}


def test_dry_run_reports_without_writing() -> None:
    released, writes = run([issue(3677, STRANDED)], [], dry_run=True)

    assert released == [3677] and writes == {}
