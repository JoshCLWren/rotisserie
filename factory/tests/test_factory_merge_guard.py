"""Auto-merge on a factory PR can only bypass the factory's own landing gates.

An auto-merge request armed while a PR was ``factory:ready`` keeps firing after
the PR is moved to blocked/migration-wait/changes-requested: GitHub never reads
factory labels. The factory never arms auto-merge, so every attached request on
a factory PR is stale and must be disarmed before the drain decides anything.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest

from tests.workflow_files import adopter_view

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / ".github" / "scripts" / "factory_merge_guard.py"
sys.path.insert(0, str(SCRIPT.parent))


def load_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("factory_merge_guard_t", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


MODULE = load_module()


@pytest.mark.parametrize(
    "label",
    [
        "factory:blocked",
        "factory:migration-wait",
        "factory:changes-requested",
        "factory:parked",
        "needs-human",
        "do-not-merge",
        "security-review",
        "ralph-status:blocked",
    ],
)
def test_every_hold_label_refuses_a_factory_merge(label: str) -> None:
    assert MODULE.hold_labels(["factory", "factory:ready", label, "via:local/x"]) == [label]


def test_hold_labels_ignore_unrelated_labels() -> None:
    assert MODULE.hold_labels(["factory:ready", "bug", "main-breakage"]) == []


def test_ready_factory_pr_with_auto_merge_is_disarmed() -> None:
    reason = MODULE.auto_merge_disarm_reason(
        ["factory", "factory:ready"], {"merge_method": "squash"}
    )
    assert reason is not None and "factory lands immediately" in reason


def test_held_or_non_ready_factory_pr_auto_merge_is_disarmed() -> None:
    blocked = MODULE.auto_merge_disarm_reason(
        ["factory", "factory:blocked"], {"merge_method": "squash"}
    )
    assert blocked == "hold labels present: factory:blocked"
    review = MODULE.auto_merge_disarm_reason(
        ["factory", "factory:review"], {"merge_method": "squash"}
    )
    assert review == "factory:ready is not present"


def test_no_auto_merge_and_non_factory_prs_are_left_alone() -> None:
    assert MODULE.auto_merge_disarm_reason(["factory:ready"], None) is None
    assert MODULE.auto_merge_disarm_reason(["bug"], {"merge_method": "squash"}) is None
    # A canonical factory branch identifies the PR even before its labels settle.
    assert (
        MODULE.auto_merge_disarm_reason([], {"merge_method": "squash"}, "factory/7-8-x")
        is not None
    )


def test_disarm_disables_only_stale_factory_auto_merges_and_reports_errors() -> None:
    calls: list[list[str]] = []

    def gh(args: list[str]) -> str:
        calls.append(list(args))
        if args[:2] == ["api", "--paginate"]:
            return "\n".join(
                json.dumps(row)
                for row in [
                    {"number": 1, "node_id": "PR_1", "head_ref": "factory/1-2-x",
                     "labels": ["factory", "factory:ready"], "auto_merge": True},
                    {"number": 2, "node_id": "PR_2", "head_ref": "human-fix",
                     "labels": ["bug"], "auto_merge": True},
                    {"number": 3, "node_id": "PR_3", "head_ref": "factory/3-4-y",
                     "labels": ["factory", "factory:blocked", "factory:migration-wait"],
                     "auto_merge": True},
                    {"number": 4, "node_id": "PR_4", "head_ref": "factory/5-6-z",
                     "labels": ["factory", "factory:ready"], "auto_merge": False},
                ]
            )
        if args[:2] == ["api", "graphql"]:
            if "PR_3" in " ".join(args):
                raise RuntimeError("could not disable")
            return "{}"
        raise AssertionError(args)

    result = MODULE.disarm("owner/repo", gh=gh)
    assert [row["pr"] for row in result["disarmed"]] == [1]
    assert result["errors"] == [{"pr": 3, "error": "could not disable"}]
    disabled = [" ".join(call) for call in calls if call[:2] == ["api", "graphql"]]
    assert len(disabled) == 2
    assert any("PR_1" in call for call in disabled)
    assert not any("PR_2" in call or "PR_4" in call for call in disabled)


@pytest.mark.parametrize(
    ("status", "contains"),
    [("ahead", True), ("identical", True), ("behind", False), ("diverged", False)],
)
def test_compare_contains_base_reads_the_head_relative_status(
    status: str, contains: bool
) -> None:
    """Only ahead/identical prove main is already in the PR head."""
    assert MODULE.compare_contains_base(status) is contains


@pytest.mark.parametrize("status", [None, "", "weird"])
def test_compare_contains_base_fails_closed_without_a_verdict(status: object) -> None:
    with pytest.raises(ValueError):
        MODULE.compare_contains_base(status)


def test_head_contains_main_reads_the_exact_compare() -> None:
    calls: list[list[str]] = []

    def gh(args: list[str]) -> str:
        calls.append(list(args))
        return json.dumps({"status": "diverged"})

    main, head = "a" * 40, "b" * 40
    assert MODULE.head_contains_main("owner/repo", main, head, gh=gh) is False
    assert calls == [["api", f"repos/owner/repo/compare/{main}...{head}"]]


def test_drain_disarms_auto_merge_before_deciding_anything() -> None:
    """GitHub --auto ignores factory labels, so it is never left armed."""
    drain = adopter_view("factory-ready-merge-drain.yml")
    guard = drain.index("Disarm stale factory auto-merge requests")
    assert guard < drain.index("Check main health before merging")
    assert guard < drain.index("Drain exact-head ready factory PRs")
    assert "factory_merge_guard.py disarm --repo" in drain


def test_single_candidate_at_an_old_base_gets_a_merge_preview() -> None:
    """Exact-head green is not landed-tree evidence when main has moved."""
    drain = adopter_view("factory-ready-merge-drain.yml")
    single = drain[
        drain.index("Single candidate: claim, merge one") :
        drain.index("Batch path:")
    ]
    check = single.index("base-contains --repo")
    probe = single.index('"$batch_script" probe')
    merge = single.index('attempt_exact_head_merge "$pr" "$expected_head" "$merge_method"')
    assert check < probe < merge
    assert 'if [[ "$preview" != \'green\' ]]' in single
    assert "merge preview onto main" in single


def test_checkpoint_handoff_never_lands_work_or_arms_auto_merge() -> None:
    """The handoff publishes an ordinary PR; only the merge gates may land it.

    The handoff marker travels in PR prose, so GitHub's default squash message
    can carry it into main's history. That is evidence of an auto-merge landing,
    not of a checkpoint merge route: the handoff module must never add one.
    """
    source = (ROOT / ".github/scripts/factory_checkpoint_handoff.py").read_text()
    assert "gh pr merge" not in source
    assert "AutoMerge" not in source
    assert "pullRequestAutoMerge" not in source


def test_a_stale_base_refuses_the_worker_direct_merge(tmp_path: Path) -> None:
    """A green head tested against an older main is not a landed-tree verdict."""
    from tests.test_factory_worker_merge_route import _merge_calls, _run_route

    fields = _run_route(tmp_path, FAKE_COMPARE_STATUS="diverged")
    assert fields["status"] == "1"
    assert fields["decision"] == "retry"
    assert "rebase and retest required" in fields["reason"]
    assert _merge_calls(fields["calls"]) == []
