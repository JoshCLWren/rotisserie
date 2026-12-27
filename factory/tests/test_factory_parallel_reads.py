"""Parallel per-item reads keep sequential-loop semantics, faster.

For review provenance, ``bounded_map`` overlaps the independent gh reads
on a bounded pool while preserving input order, the exact fetch set, and
earliest-in-input-order failure. Merge-state fill is the GraphQL batch
reader in factory_pr_merge_state (#622); the fill tests here pin its
per-row REST fallback semantics -- input order, per-row UNKNOWN
isolation, and earliest-in-input-order failure -- which the batch path
preserves byte for byte.
"""

from __future__ import annotations

import importlib.util
import sys
import threading
import time
import types
from pathlib import Path
from typing import Any

import factory_pr_merge_state as merge_state
import pytest
from factory_discovery import PARALLEL_READ_WORKERS, bounded_map

SCRIPTS = Path(__file__).resolve().parents[1] / ".github" / "scripts"


@pytest.fixture(scope="module")
def controller() -> types.ModuleType:
    """Load the factory work controller once for this regression module."""
    spec = importlib.util.spec_from_file_location(
        "factory_work_controller", SCRIPTS / "factory-work-controller.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class Tracker:
    """Record calls and concurrency while finishing out of order."""

    def __init__(self, delay: Any) -> None:
        self._delay = delay
        self._lock = threading.Lock()
        self.active = 0
        self.peak = 0
        self.calls: list[Any] = []

    def run(self, item: Any) -> Any:
        with self._lock:
            self.active += 1
            self.peak = max(self.peak, self.active)
            self.calls.append(item)
        try:
            time.sleep(self._delay(item))
            return item
        finally:
            with self._lock:
                self.active -= 1


def reversed_delay(count: int) -> Any:
    return lambda item: (count - item) * 0.01


def test_bounded_map_assembles_in_input_order_with_bounded_concurrency() -> None:
    tracker = Tracker(reversed_delay(12))

    result = bounded_map(lambda item: tracker.run(item) * 10, range(12))

    assert result == [item * 10 for item in range(12)]
    assert sorted(tracker.calls) == list(range(12))
    assert 2 <= tracker.peak <= PARALLEL_READ_WORKERS


def test_bounded_map_respects_a_smaller_worker_bound() -> None:
    tracker = Tracker(reversed_delay(8))

    bounded_map(tracker.run, range(8), workers=2)

    assert tracker.peak <= 2


def test_bounded_map_earliest_input_error_wins() -> None:
    def fail(item: int) -> int:
        # The later item fails first in wall time; input order still wins.
        time.sleep((4 - item) * 0.01)
        if item in (1, 3):
            raise RuntimeError(f"boom-{item}")
        return item

    with pytest.raises(RuntimeError, match="boom-1"):
        bounded_map(fail, range(4))


def test_bounded_map_empty_and_single_run_inline() -> None:
    assert bounded_map(lambda item: item + 1, []) == []
    assert bounded_map(lambda item: item + 1, [41]) == [42]


def pr_row(number: int, mergeable: str = "UNKNOWN", *, factory: bool = True) -> dict[str, Any]:
    labels = [{"name": "factory"}, {"name": "factory:review"}] if factory else [{"name": "bug"}]
    return {
        "number": number,
        "mergeable": mergeable,
        "mergeStateStatus": "UNKNOWN",
        "labels": labels,
    }


def live_pr(number: int, *, mergeable: bool = True) -> dict[str, Any]:
    return {
        "number": number,
        "title": f"PR {number}",
        "state": "open",
        "mergeable": mergeable,
        "mergeable_state": "clean" if mergeable else "dirty",
        "head": {"sha": "a" * 40, "ref": f"factory/29-{number}"},
        "base": {"ref": "main", "repo": {"full_name": "acme/widgets"}},
        "user": {"login": "factory[bot]"},
        "draft": False,
    }


def test_fill_merge_state_fills_only_unknown_factory_rows_in_order() -> None:
    rows = [
        pr_row(101, "MERGEABLE"),
        pr_row(102),
        pr_row(103, factory=False),
        pr_row(104),
    ]
    tracker = Tracker(lambda item: (104 - item) * 0.01)

    def read_pr(number: int) -> dict[str, Any]:
        tracker.run(number)
        return live_pr(number, mergeable=number == 102)

    filled = merge_state.fill_merge_state(rows, read_pr)

    assert [row["number"] for row in filled] == [101, 102, 103, 104]
    assert filled[0] is rows[0]
    assert filled[2] is rows[2]
    assert filled[1]["mergeable"] == "MERGEABLE"
    assert filled[3]["mergeable"] == "CONFLICTING"
    assert sorted(tracker.calls) == [102, 104]


def test_fill_merge_state_unreadable_read_isolated_to_unknown_row() -> None:
    rows = [pr_row(201), pr_row(202), pr_row(203)]

    def read_pr(number: int) -> dict[str, Any]:
        if number == 202:
            raise RuntimeError("gh unavailable")
        return live_pr(number)

    filled = merge_state.fill_merge_state(rows, read_pr)

    assert [row["mergeable"] for row in filled] == ["MERGEABLE", "UNKNOWN", "MERGEABLE"]


def test_fill_merge_state_unexpected_error_is_earliest_in_input_order() -> None:
    rows = [pr_row(301), pr_row(302), pr_row(303)]

    def read_pr(number: int) -> dict[str, Any]:
        time.sleep((304 - number) * 0.01)
        if number in (301, 303):
            raise OSError(f"boom-{number}")
        return live_pr(number)

    with pytest.raises(OSError, match="boom-301"):
        merge_state.fill_merge_state(rows, read_pr)


def test_fill_merge_state_without_pending_rows_reads_nothing() -> None:
    rows = [pr_row(401, "MERGEABLE"), pr_row(402, factory=False)]

    def read_pr(number: int) -> dict[str, Any]:
        raise AssertionError("settled rows must not be re-read")

    assert merge_state.fill_merge_state(rows, read_pr) == rows


def review_pr(number: int, head: str) -> dict[str, Any]:
    return {
        "number": number,
        "state": "OPEN",
        "isDraft": False,
        "title": f"PR {number}",
        "labels": [
            {"name": "factory"},
            {"name": "factory:unowned"},
            {"name": "factory:review"},
        ],
        "headRefName": f"factory/29-{number}-opencode-free",
        "headRefOid": head,
        "body": "Closes #1386.",
        "createdAt": "2026-08-16T00:00:00Z",
    }


def test_review_provenance_reads_overlap_and_assemble_in_candidate_order(
    controller: types.ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    numbers = [501, 502, 503, 504, 505, 506]
    prs = [review_pr(number, "a" * 40) for number in numbers]
    tracker = Tracker(lambda item: (506 - item) * 0.01)

    def provenance(number: int) -> tuple[set[str], set[str]]:
        tracker.run(number)
        return {str(number)}, {f"model-{number}"}

    monkeypatch.setattr(controller, "pr_review_provenance", provenance)

    candidates = controller.resolve_review_head_contributors(
        controller.build_candidates([], prs), prs
    )

    by_number = {candidate.number: candidate for candidate in candidates}
    assert [by_number[n].head_contributors for n in numbers] == [
        frozenset({str(n)}) for n in numbers
    ]
    assert [by_number[n].head_author_models for n in numbers] == [
        frozenset({f"model-{n}"}) for n in numbers
    ]
    assert sorted(tracker.calls) == numbers
    assert 2 <= tracker.peak <= PARALLEL_READ_WORKERS


def test_review_provenance_skips_invalid_heads_and_respects_the_cap(
    controller: types.ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    prs = [review_pr(601, "short"), *[review_pr(n, "b" * 40) for n in (602, 603, 604, 605)]]
    calls: list[int] = []

    def provenance(number: int) -> tuple[set[str], set[str]]:
        calls.append(number)
        return {str(number)}, set()

    monkeypatch.setattr(controller, "pr_review_provenance", provenance)
    monkeypatch.setattr(controller, "REVIEW_CONTRIBUTOR_LOOKUP_LIMIT", 2)

    candidates = controller.resolve_review_head_contributors(
        controller.build_candidates([], prs), prs
    )

    # The cap slices the candidate list before the head filter, exactly as
    # the sequential loop did: the invalid head consumes one slot.
    assert calls == [602]
    by_number = {candidate.number: candidate for candidate in candidates}
    assert by_number[601].head_contributors == frozenset()
    assert by_number[602].head_contributors == frozenset({"602"})
    assert by_number[603].head_contributors == frozenset()
    assert by_number[604].head_contributors == frozenset()


def test_review_provenance_earliest_input_error_wins(
    controller: types.ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    prs = [review_pr(n, "c" * 40) for n in (701, 702, 703, 704)]

    def provenance(number: int) -> tuple[set[str], set[str]]:
        time.sleep((704 - number) * 0.01)
        if number in (702, 704):
            raise RuntimeError(f"boom-{number}")
        return set(), set()

    monkeypatch.setattr(controller, "pr_review_provenance", provenance)

    with pytest.raises(RuntimeError, match="boom-702"):
        controller.resolve_review_head_contributors(controller.build_candidates([], prs), prs)


@pytest.fixture
def roster_review_reads(controller: types.ModuleType, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Run real roster selection and exact-head CI admission, with GitHub I/O stubbed."""
    from types import SimpleNamespace

    from tests.test_factory_re_age_provenance import AUTHOR, HEAD, TestReAgeProvenance

    re_age = TestReAgeProvenance()
    re_age.setUp()
    prs = []
    checks = {}
    provenance_reads = []
    lineage_reads = []
    claims = []
    monkeypatch.delenv("FACTORY_JEV_RANKING_FILE", raising=False)
    monkeypatch.setattr(controller, "list_issues", list)
    monkeypatch.setattr(controller, "list_prs", lambda: prs)
    monkeypatch.setattr(
        controller.factory_dispatch_holds, "stamp", lambda _repo, rows, _issues: rows
    )
    monkeypatch.setattr(controller.factory_dispatch_holds, "released", lambda *_: True)
    monkeypatch.setattr(controller, "load_no_diff_attempt_records", lambda: [])
    monkeypatch.setattr(controller.factory_issue_intake_guard, "request_splits_gh", lambda *_: None)
    monkeypatch.setattr(
        controller,
        "ready_pool",
        lambda *_a, **_k: SimpleNamespace(
            candidates=[
                controller.Candidate(
                    "pr", pr["number"], 3, 0, pr["createdAt"], stage="factory:review"
                )
                for pr in prs
            ],
        ),
    )
    monkeypatch.setattr(
        controller, "target_json", lambda _n: {"labels": [{"name": "factory:review"}]}
    )

    def required(number: int) -> str:
        state = checks[number]
        if state == "UNREADABLE":
            raise RuntimeError("inventory unavailable")
        return '[{"state":"' + state + '"}]'

    def fetch(path: str) -> Any:
        if path.startswith("pulls/"):
            row = next(pr for pr in prs if pr["number"] == int(path.split("/")[1]))
            return {"state": "open", "head": {"sha": row["headRefOid"]}}
        assert path.startswith("commits/") and "/check-runs?" in path
        return {"total_count": 0, "check_runs": []}

    def lineage(args: list[str]) -> Any:
        path = args[-1].removeprefix(f"repos/{controller.REPO}/").partition("?")[0]
        lineage_reads.append(path)
        return re_age.read(path)

    def contributor(number: int) -> tuple[set[str], set[str]]:
        provenance_reads.append(number)
        return ({"17"} if number == 8001 else set()), set()

    monkeypatch.setattr(controller, "required_check_rows", required)
    monkeypatch.setattr(controller, "repo_check_fetch", fetch)
    monkeypatch.setattr(controller, "gh_json", lineage)
    monkeypatch.setattr(controller, "pr_review_provenance", contributor)
    monkeypatch.setattr(
        controller,
        "assign_candidate",
        lambda candidate, _worker, **_kw: claims.append(candidate) or True,
    )

    def add(number: int, state: str) -> None:
        row = review_pr(number, HEAD)
        if number == 8153:
            row["headRefName"] = re_age.current["head"]["ref"]
        prs.append(row)
        checks[number] = state

    return SimpleNamespace(
        add=add,
        checks=checks,
        provenance=provenance_reads,
        lineage=lineage_reads,
        claims=claims,
        author=AUTHOR,
    )


def test_roster_held_reviews_make_no_provenance_reads(
    controller: types.ModuleType,
    roster_review_reads: Any,
) -> None:
    harness = roster_review_reads
    harness.add(8001, "PENDING")
    harness.add(8153, "FAILURE")
    harness.add(8190, "UNREADABLE")

    assert controller.assign_from_pool("17", batch_reconciled=True) is None
    # Old eager selection read each candidate's comments plus the re-age chain.
    assert harness.provenance == []
    assert harness.lineage == []
    assert harness.claims == []

    # A new observation can make that exact review eligible on the next pass.
    harness.checks[8153] = "SUCCESS"
    picked = controller.assign_from_pool("17", batch_reconciled=True)
    assert picked is not None and picked.number == 8153
    assert harness.provenance == [8153]
    assert {"pulls/8081", "issues/8081/comments", "pulls/8081/commits"} <= set(harness.lineage)
    assert harness.author in picked.head_author_models


def test_roster_lazy_lineage_keeps_order_and_blocks_contributor(
    controller: types.ModuleType,
    roster_review_reads: Any,
) -> None:
    harness = roster_review_reads
    harness.add(8001, "SUCCESS")
    harness.add(8153, "SUCCESS")
    harness.add(8190, "SUCCESS")

    picked = controller.assign_from_pool("17", batch_reconciled=True)
    # Review the next ranked independent PR, not the contributing worker's own PR
    # or the younger third PR. No provenance reads on the unneeded third PR.
    assert picked is not None and picked.number == 8153
    assert [row.number for row in harness.claims] == [8153]
    assert harness.provenance == [8001, 8153]
    assert harness.author in picked.head_author_models
