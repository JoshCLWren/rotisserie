"""Duplicate PRs never abort dispatch; one failing item never aborts the pass.

The crash this pins: a self-heal retry or a superseding attempt left two open
PRs claiming one issue, and ``assign_from_pool`` raised
``RuntimeError('Multiple open PRs claim this issue. Select the PR directly.')``
from the issue-target resolution. That exception ended the whole dispatcher
pass, so unrelated work was never assigned either.
"""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import factory_duplicate_pr_selection as duplicate_prs
import factory_issue_pr_guard as issue_pr_guard
import factory_item_isolation as isolation
import pytest
from tests.shell_split_support import primitives_text

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / ".github" / "scripts"
ISSUE = 9001


@pytest.fixture(scope="module")
def controller() -> types.ModuleType:
    """Load the work controller once for dispatch and isolation tests."""
    spec = importlib.util.spec_from_file_location(
        "factory_work_controller_duplicate_prs", SCRIPTS / "factory-work-controller.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def pr(
    number: int,
    updated: str,
    *labels: str,
    stage: str = "factory:review",
    body: str = f"Closes #{ISSUE}",
    branch: str = "",
) -> dict[str, Any]:
    """One open PR claiming the issue, in the dispatcher's field names."""
    return {
        "number": number,
        "state": "OPEN",
        "title": f"Fix #{ISSUE}",
        "body": body,
        "headRefName": branch or f"factory/7-{ISSUE}-try-{number}",
        "headRefOid": str(number % 10) * 40,
        "createdAt": "2026-12-01T00:00:00Z",
        "updatedAt": updated,
        "labels": [{"name": name} for name in ("factory", "factory:unowned", stage, *labels)],
        "isDraft": False,
    }


def issue(number: int = ISSUE, *labels: str) -> dict[str, Any]:
    return {
        "number": number,
        "title": f"Issue {number}",
        "body": "Fix it.",
        "state": "OPEN",
        "labels": [{"name": name} for name in ("factory", "factory:unowned", *labels)],
        "createdAt": "2026-12-01T00:00:00Z",
        "updatedAt": "2026-12-01T00:00:00Z",
    }


def wired_pool(
    monkeypatch: pytest.MonkeyPatch,
    controller: types.ModuleType,
    prs: list[dict[str, Any]],
) -> list[Any]:
    """Point ``assign_from_pool`` at two PR candidates and record the lease."""
    selected: list[Any] = []
    candidates = [
        controller.Candidate("pr", int(row["number"]), 3, 0, str(row["createdAt"]),
                             stage="factory:review")
        for row in prs
    ]
    monkeypatch.setattr(controller, "reconcile_stale_leases", lambda: [])
    monkeypatch.setattr(controller, "reconcile_contradictory_labels", lambda: [])
    monkeypatch.setattr(controller, "list_issues", lambda: [issue()])
    monkeypatch.setattr(controller, "list_prs", lambda: prs)
    monkeypatch.setattr(controller, "load_no_diff_attempt_records", lambda **_: [])
    monkeypatch.setattr(controller, "rotisserie_issue_intake", lambda *_a, **_k: None)
    monkeypatch.setattr(controller, "build_candidates", lambda *_a, **_k: candidates)
    monkeypatch.setattr(controller, "resolve_review_head_contributors", lambda rows, _p: rows)
    monkeypatch.setattr(controller, "order_candidates_for_worker", lambda rows, _w: rows)
    monkeypatch.setattr(controller, "candidate_is_live_executable", lambda _c: True)
    monkeypatch.setattr(controller, "issue_excludes_worker_on_strike_retry", lambda *_: False)
    monkeypatch.setattr(controller, "assign_candidate", lambda candidate, *_a, **_k: (
        selected.append(candidate) or True
    ))
    monkeypatch.setattr(controller.factory_issue_intake_guard, "request_splits_gh",
                        lambda *_a: [])
    monkeypatch.setenv("FACTORY_JEV_RANKING_FILE", "")
    return selected


def test_selection_prefers_the_actively_leased_pr() -> None:
    """The worker already advancing an older PR keeps it; the fresh one waits."""
    rows = [pr(501, "2026-12-10T00:00:00Z", "factory:7"),
            pr(502, "2026-12-12T00:00:00Z")]
    chosen = duplicate_prs.select(rows, ISSUE)
    assert chosen.picked == 501
    assert chosen.ignored == (502,)
    assert "actively leased by factory:7" in chosen.reason


def test_selection_prefers_the_most_recently_updated_pr() -> None:
    rows = [pr(501, "2026-12-10T00:00:00Z"),
            pr(502, "2026-12-12T00:00:00Z")]
    chosen = duplicate_prs.select(rows, ISSUE)
    assert chosen.picked == 502
    assert duplicate_prs.describe(chosen).count("#502") >= 1
    assert "#501" in duplicate_prs.describe(chosen)


def test_both_mid_review_and_both_leased_picks_the_recent_one() -> None:
    """Two live mid-review PRs still resolve deterministically, never raising."""
    rows = [pr(501, "2026-12-10T00:00:00Z", "factory:7", stage="factory:review"),
            pr(502, "2026-12-12T00:00:00Z", "factory:8", stage="factory:review")]
    chosen = duplicate_prs.select(rows, ISSUE)
    assert chosen.picked == 502 and chosen.ignored == (501,)
    assert "most recently updated of 2 leased PRs" in chosen.reason


def test_a_duplicate_older_than_24h_is_ignored_without_raising() -> None:
    rows = [pr(501, "2026-11-01T00:00:00Z"),
            pr(502, "2026-12-12T00:00:00Z")]
    chosen = duplicate_prs.select(rows, ISSUE)
    assert chosen.picked == 502 and chosen.ignored == (501,)


def test_an_unheld_pr_beats_an_agent_held_one() -> None:
    rows = [pr(501, "2026-12-12T00:00:00Z", "agent:codex"),
            pr(502, "2026-12-10T00:00:00Z")]
    chosen = duplicate_prs.select(rows, ISSUE)
    assert chosen.picked == 502 and chosen.ignored == (501,)


def test_a_tie_is_deterministic_by_pr_number() -> None:
    rows = [pr(501, "2026-12-12T00:00:00Z"), pr(502, "2026-12-12T00:00:00Z")]
    assert duplicate_prs.select(rows, ISSUE).picked == 502


def test_issue_target_with_two_leased_prs_never_crashes_the_pass(
    controller: types.ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The old path raised here; the pass keeps its deterministic pick."""
    prs = [pr(501, "2026-12-10T00:00:00Z", "factory:7"),
           pr(502, "2026-12-12T00:00:00Z", "factory:8")]
    selected = wired_pool(monkeypatch, controller, prs)
    isolation.reset()

    candidate = controller.assign_from_pool("6", target=("issue", ISSUE))

    assert candidate is not None and candidate.number == 502
    assert [row.number for row in selected] == [502]
    stderr = capsys.readouterr().err
    assert "advancing #502" in stderr and "#501" in stderr
    summary = isolation.annotate({})
    assert summary["duplicate_prs"] == {
        "issue": ISSUE, "picked": 502, "ignored": [501],
        "reason": "actively leased by factory:8; most recently updated of 2 leased PRs",
    }


def test_issue_target_prefers_the_leased_older_pr(
    controller: types.ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    prs = [pr(501, "2026-12-10T00:00:00Z", "factory:7"),
           pr(502, "2026-12-12T00:00:00Z")]
    selected = wired_pool(monkeypatch, controller, prs)
    isolation.reset()
    candidate = controller.assign_from_pool("6", target=("issue", ISSUE))
    assert candidate is not None and candidate.number == 501
    assert [row.number for row in selected] == [501]


def test_targeted_pass_json_names_the_duplicate_decision(
    controller: types.ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Operators see the picked and ignored PRs in the pass result, not only stderr."""
    import factory_completion_controller as completion

    monkeypatch.setattr(completion, "durable_factory_state", lambda: ({}, {}))
    monkeypatch.setattr(completion, "load_manifest_candidates", lambda: [])
    monkeypatch.setattr(completion, "capacity_report", lambda *_a, **_kw: {
        "executable_candidates": [{"worker": "1000000000001"}],
    })
    monkeypatch.setattr(controller, "worker_sources", lambda: {"1000000000001": "opencode-free"})
    chosen = duplicate_prs.select(
        [pr(501, "2026-12-10T00:00:00Z"), pr(502, "2026-12-12T00:00:00Z")], ISSUE
    )

    def assign(worker: str, **_: Any) -> Any:
        duplicate_prs.record(chosen)
        return SimpleNamespace(kind="issue", number=ISSUE, stage="factory:building",
                               conflicted=False)

    monkeypatch.setattr(controller, "assign", assign)
    monkeypatch.setattr(controller, "assignment_context", lambda c, worker: {
        "worker": worker, "claim_id": "synthetic", "kind": c.kind, "number": c.number,
    })
    monkeypatch.setattr(controller, "run_gh", lambda _argv: None)
    monkeypatch.setattr(controller.factory_active_workers, "record_dispatch",
                        lambda *_a, **_k: None)

    result = controller.dispatch_target("issue", ISSUE, "implement")

    assert result["status"] == "dispatched"
    assert result["duplicate_prs"] == {
        "issue": ISSUE, "picked": 502, "ignored": [501],
        "reason": "most recently updated; no PR is leased",
    }


def test_one_worker_raising_does_not_stop_the_pass(
    controller: types.ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A surprising payload on one item is recorded; the next worker still runs."""
    import factory_completion_controller as completion
    import factory_worker_slots as worker_slots

    monkeypatch.setattr(worker_slots, "slots", lambda: [
        SimpleNamespace(source="opencode-free", index=0, worker="1000000000001"),
        SimpleNamespace(source="opencode-free", index=1, worker="1000000000002"),
    ])
    monkeypatch.setattr(completion, "durable_factory_state", lambda: ({}, {}))
    monkeypatch.setattr(completion, "load_manifest_candidates", lambda: [])
    monkeypatch.setattr(completion, "capacity_report", lambda *_a, **_kw: {
        "executable_candidates": [
            {"worker": "1000000000001"}, {"worker": "1000000000002"},
        ],
    })
    monkeypatch.setattr(controller, "worker_sources", lambda: {
        "1000000000001": "opencode-free", "1000000000002": "opencode-free",
    })
    calls: list[str] = []

    def assign(worker: str, **_: Any) -> Any:
        calls.append(worker)
        if worker.endswith("1"):
            raise KeyError("unexpected payload shape")
        return SimpleNamespace(kind="issue", number=5147, stage="factory:building",
                               conflicted=False)

    monkeypatch.setattr(controller, "assign", assign)
    monkeypatch.setattr(controller, "assignment_context", lambda c, worker: {
        "worker": worker, "claim_id": "synthetic", "kind": c.kind, "number": c.number,
    })
    monkeypatch.setattr(controller, "run_gh", lambda _argv: None)
    monkeypatch.setattr(controller.factory_active_workers, "record_dispatch",
                        lambda *_a, **_k: None)

    result = controller.dispatch_next("opencode-go", "opencode-go/hy4-flash-free")

    assert calls == ["1000000000001", "1000000000002"]
    assert result["status"] == "dispatched" and result["worker"] == "1000000000002"
    failures = result["item_failures"]
    assert failures[0]["item"] == "worker 1000000000001"
    assert "KeyError:" in failures[0]["reason"]
    assert "unexpected payload shape" in failures[0]["reason"]
    assert failures[0]["action"] == "skipped; pass continued"


def test_a_store_fault_aborts_instead_of_skipping_other_workers(
    controller: types.ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Store and credential faults are global: continuing cannot help."""
    import factory_completion_controller as completion
    import factory_worker_slots as worker_slots
    from factory_libsql import StoreUnavailable

    monkeypatch.setattr(worker_slots, "slots", lambda: [
        SimpleNamespace(source="opencode-free", index=0, worker="1000000000001"),
        SimpleNamespace(source="opencode-free", index=1, worker="1000000000002"),
    ])
    monkeypatch.setattr(completion, "durable_factory_state", lambda: ({}, {}))
    monkeypatch.setattr(completion, "load_manifest_candidates", lambda: [])
    monkeypatch.setattr(completion, "capacity_report", lambda *_a, **_kw: {
        "executable_candidates": [
            {"worker": "1000000000001"}, {"worker": "1000000000002"},
        ],
    })
    monkeypatch.setattr(controller, "worker_sources", lambda: {
        "1000000000001": "opencode-free", "1000000000002": "opencode-free",
    })
    calls: list[str] = []

    def assign(worker: str, **_: Any) -> Any:
        calls.append(worker)
        raise StoreUnavailable("store down")

    monkeypatch.setattr(controller, "assign", assign)

    with pytest.raises(StoreUnavailable, match="store down"):
        controller.dispatch_next("opencode-go", "opencode-go/hy4-flash-free")
    assert calls == ["1000000000001"]


def test_credential_fault_is_global_but_an_unknown_target_is_item_local() -> None:
    from factory_crash import GitHubCallError

    assert isolation.classify(GitHubCallError("HTTP 401: Bad credentials")) == (
        "GitHub credentials or App identity"
    )
    assert isolation.classify(RuntimeError("Multiple open PRs claim this issue")) is None


def test_admission_suppresses_an_issue_with_an_open_reference_pr() -> None:
    """A ``Refs`` PR on a hand-named branch is live work for the whole issue."""
    from factory_work_policy import build_candidates
    from tests.test_factory_work_policy import issue_fixture

    row = {
        "number": 6108, "state": "OPEN", "title": "P0", "body": "Refs #4853.",
        "headRefName": "chatgpt/p0", "labels": [{"name": "factory"}],
    }
    found = build_candidates([issue_fixture(4853)], [row])
    assert [candidate for candidate in found if candidate.kind == "issue"] == []


def test_admission_suppresses_a_checkpoint_branch_without_a_closing_line() -> None:
    from factory_work_policy import build_candidates
    from tests.test_factory_work_policy import issue_fixture

    row = {
        "number": 6884, "state": "OPEN", "title": "Work", "body": "Model: x",
        "headRefName": "factory/work-checkpoints/issue-4853/x/99",
        "labels": [{"name": "factory"}, {"name": "factory:unowned"}],
    }
    found = build_candidates([issue_fixture(4853)], [row], intake_holds=False)
    assert [candidate for candidate in found if candidate.kind == "issue"] == []


def test_admission_suppresses_a_hand_named_issue_branch() -> None:
    from factory_work_policy import build_candidates
    from tests.test_factory_work_policy import issue_fixture

    row = {
        "number": 6900, "state": "OPEN", "title": "Panel", "body": "Implements it.",
        "headRefName": "issue-4853-feedback-panel", "labels": [{"name": "factory"}],
    }
    found = build_candidates([issue_fixture(4853)], [row])
    assert [candidate for candidate in found if candidate.kind == "issue"] == []


def test_a_part_of_slice_still_leaves_remaining_work_eligible() -> None:
    """Partial delivery is not a duplicate whole-issue claim."""
    from factory_work_policy import build_candidates
    from tests.test_factory_work_policy import issue_fixture

    row = {
        "number": 5737, "state": "OPEN", "title": "Slice", "body": "Part of #4853.",
        "headRefName": "local/slice-5737", "labels": [],
    }
    found = build_candidates([issue_fixture(4853)], [row], intake_holds=False)
    assert [(c.kind, c.number) for c in found] == [("issue", 4853)]


def test_an_agent_held_pr_blocks_a_new_whole_issue_start() -> None:
    """The outside worker's label is the cross-fleet claim the factory can see."""
    from factory_work_policy import build_candidates
    from tests.test_factory_work_policy import issue_fixture

    row = {
        "number": 6108, "state": "OPEN", "title": "P0", "body": "Refs #4853.",
        "headRefName": "chatgpt/p0",
        "labels": [{"name": "factory"}, {"name": "agent:codex"}],
    }
    assert build_candidates([issue_fixture(4853)], [row], intake_holds=False) == []


def test_an_agent_claimed_issue_is_not_offered_for_implementation() -> None:
    """An outside label claim already makes the issue someone else's live work."""
    from factory_work_policy import build_candidates

    assert build_candidates([issue(4853, "agent:codex")], []) == []


def test_whole_issue_claims_reads_references_checkpoints_and_hand_branches() -> None:
    assert issue_pr_guard.whole_issue_claims(
        {"head": {"ref": "chatgpt/p0"}, "body": "Refs #4853", "title": ""}
    ) == 4853
    assert issue_pr_guard.whole_issue_claims(
        {"head": {"ref": "factory/work-checkpoints/issue-4853/x"}, "body": "", "title": ""}
    ) == 4853
    assert issue_pr_guard.whole_issue_claims(
        {"head": {"ref": "issue-4853-panel"}, "body": "", "title": ""}
    ) == 4853
    assert issue_pr_guard.whole_issue_claims(
        {"head": {"ref": "local/slice"}, "body": "Part of #4853.", "title": ""}
    ) is None
    assert issue_pr_guard.whole_issue_claims(
        {"head": {"ref": "local/x"}, "body": "Closes #4853.", "title": "", "state": "closed"}
    ) is None


def test_the_worker_claim_guard_reads_the_cross_fleet_shapes() -> None:
    """The shared shell claim guard covers checkpoint and hand-named branches."""
    primitives = primitives_text(SCRIPTS / "free-model-factory-worker-primitives.sh")
    start = primitives.index("issue_has_open_factory_pr() {")
    body = primitives[start:primitives.index("\n}\n", start)]
    assert "work-checkpoints/issue-" in body
    assert "issue[-/]" in body
    assert "refs?" in body
