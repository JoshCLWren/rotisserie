"""Auto-merge on a factory PR can only bypass the factory's own landing gates.

An auto-merge request armed while a PR was ``factory:ready`` keeps firing after
the PR is moved to blocked/migration-wait/changes-requested: GitHub never reads
factory labels. The drain therefore reconciles every attached request after
verifying exact-main health: held/failed/stale pieces are disarmed, eligible
pieces arm only on verified green main, and approval-promoted or
unverified-health pieces queue for the serialized drain instead of arming.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest
import yaml
from tests.workflow_files import adopter_view

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / ".github" / "scripts" / "factory_merge_guard.py"
CONTROLLER = ROOT / ".github" / "scripts" / "factory-review-controller.py"
WORKFLOW = ROOT.parent / ".github" / "workflows" / "factory-ready-merge-drain.yml"
sys.path.insert(0, str(SCRIPT.parent))


def load_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("factory_merge_guard_t", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


MODULE = load_module()


def load_controller() -> ModuleType:
    spec = importlib.util.spec_from_file_location("factory_review_controller_t", CONTROLLER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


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


def test_ready_factory_pr_with_auto_merge_is_not_disarmed_by_labels_alone() -> None:
    # Labels alone no longer blanket-disarm a ready piece: the reconcile
    # decision reads its approval, checks, and base state first.
    reason = MODULE.auto_merge_disarm_reason(
        ["factory", "factory:ready"], {"merge_method": "squash"}
    )
    assert reason is None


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
        MODULE.auto_merge_disarm_reason([], {"merge_method": "squash"}, "factory/7-8-x") is not None
    )


def test_disarm_disables_only_stale_factory_auto_merges_and_reports_errors() -> None:
    calls: list[list[str]] = []

    def gh(args: list[str]) -> str:
        calls.append(list(args))
        if args[:2] == ["api", "--paginate"]:
            return "\n".join(
                json.dumps(row)
                for row in [
                    {
                        "number": 1,
                        "node_id": "PR_1",
                        "head_ref": "factory/1-2-x",
                        "labels": ["factory", "factory:ready"],
                        "auto_merge": True,
                    },
                    {
                        "number": 2,
                        "node_id": "PR_2",
                        "head_ref": "human-fix",
                        "labels": ["bug"],
                        "auto_merge": True,
                    },
                    {
                        "number": 3,
                        "node_id": "PR_3",
                        "head_ref": "factory/3-4-y",
                        "labels": ["factory", "factory:blocked", "factory:migration-wait"],
                        "auto_merge": True,
                    },
                    {
                        "number": 4,
                        "node_id": "PR_4",
                        "head_ref": "factory/5-6-z",
                        "labels": ["factory", "factory:ready"],
                        "auto_merge": False,
                    },
                ]
            )
        if args[:2] == ["api", "graphql"]:
            if "PR_3" in " ".join(args):
                raise RuntimeError("could not disable")
            return "{}"
        raise AssertionError(args)

    result = MODULE.disarm("owner/repo", gh=gh)
    # PR 1 is ready and unheld: labels alone no longer disarm it. PR 3 is
    # held, so its disable is attempted and its failure reported.
    assert result["disarmed"] == []
    assert result["errors"] == [{"pr": 3, "error": "could not disable"}]
    disabled = [" ".join(call) for call in calls if call[:2] == ["api", "graphql"]]
    assert len(disabled) == 1
    assert any("PR_3" in call for call in disabled)
    assert not any("PR_1" in call or "PR_2" in call or "PR_4" in call for call in disabled)


@pytest.mark.parametrize(
    ("status", "contains"),
    [("ahead", True), ("identical", True), ("behind", False), ("diverged", False)],
)
def test_compare_contains_base_reads_the_head_relative_status(status: str, contains: bool) -> None:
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


def test_drain_verifies_main_health_before_reconciling_auto_merge() -> None:
    """GitHub --auto ignores factory labels, so it is reconciled, not trusted;
    and no PR is armed before exact-main health is verified (approval-promoted
    pieces queue for the serialized drain instead of arming same-run)."""
    drain = adopter_view("factory-ready-merge-drain.yml")
    guard = drain.index("Reconcile factory auto-merge requests")
    health = drain.index("Check main health before merging")
    sweep = drain.index("factory_outside_approval.py sweep")
    assert sweep < health < guard < drain.index("Drain exact-head ready factory PRs")
    assert "factory_merge_guard.py reconcile" in drain
    assert "--merge-method" in drain
    assert "--main-health" in drain and "--drain-only" in drain
    assert "steps.main_health.outputs.state" in drain
    assert "steps.promote_formal.outputs.promoted" in drain
    assert "factory_merge_guard.py disarm --repo" not in drain


def test_single_candidate_at_an_old_base_gets_a_merge_preview() -> None:
    """Exact-head green is not landed-tree evidence when main has moved."""
    drain = adopter_view("factory-ready-merge-drain.yml")
    single = drain[drain.index("Single candidate: claim, merge one") : drain.index("Batch path:")]
    check = single.index("base-contains --repo")
    probe = single.index('"$batch_script" probe')
    merge = single.index('attempt_exact_head_merge "$pr" "$expected_head" "$merge_method"')
    assert check < probe < merge
    assert "if [[ \"$preview\" != 'green' ]]" in single
    assert "merge preview onto main" in single


def test_a_hold_applied_after_the_probe_is_seen_by_the_merge_time_reread() -> None:
    """The single path's preview can outlive the label read that admitted it."""
    reads = iter(
        [
            json.dumps(["factory", "factory:ready"]),
            json.dumps(["factory", "factory:ready", "factory:blocked"]),
        ]
    )
    calls: list[list[str]] = []

    def gh(args: list[str]) -> str:
        calls.append(list(args))
        return next(reads)

    assert MODULE.hold_state("owner/repo", 7, gh=gh) == {"held": []}
    # The hold lands while the merge preview runs; the pre-merge re-read refuses.
    assert MODULE.hold_state("owner/repo", 7, gh=gh) == {"held": ["factory:blocked"]}
    assert calls == [
        ["api", "repos/owner/repo/pulls/7", "--jq", "[.labels[].name]"],
        ["api", "repos/owner/repo/pulls/7", "--jq", "[.labels[].name]"],
    ]


def test_hold_state_fails_closed_when_the_read_is_unusable() -> None:
    def gh(args: list[str]) -> str:
        return "not-json"

    with pytest.raises(ValueError):
        MODULE.hold_state("owner/repo", 7, gh=gh)


def test_both_merge_paths_recheck_holds_right_before_merging() -> None:
    """One shared hold check keeps the single and batch paths from diverging."""
    drain = adopter_view("factory-ready-merge-drain.yml")
    single = drain[drain.index("Single candidate:") : drain.index("Batch path:")]
    batch = drain[drain.index("Batch path:") :]
    merge = 'attempt_exact_head_merge "$pr" "$expected_head" "$merge_method"'
    for block in (single, batch):
        assert block.index("recheck_holds_before_merge") < block.index(merge)
    # The single path's re-read follows the preview probe it cannot trust.
    assert single.index('"$batch_script" probe') < single.index("recheck_holds_before_merge")
    assert "factory_merge_guard.py holds --repo" in drain


def _drain_run_script() -> str:
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    for job in workflow["jobs"].values():
        for step in job.get("steps", []):
            if step.get("name") == "Drain exact-head ready factory PRs":
                return str(step["run"])
    raise AssertionError("drain step not found")


def _hold_recheck_function() -> str:
    run = _drain_run_script()
    start = run.index("recheck_holds_before_merge() {")
    return run[start : run.index("\n}\n", start) + 3]


def test_single_path_refuses_a_hold_applied_after_the_probe(tmp_path: Path) -> None:
    """A hold applied while the preview probe ran stops the merge call."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_python = bin_dir / "python3"
    fake_python.write_text(
        "#!/usr/bin/env bash\n"
        'printf "python %s\\n" "$*" >> "${CALL_LOG:?}"\n'
        "printf '%s\\n' \"${FAKE_HOLDS_JSON:?}\"\n",
        encoding="utf-8",
    )
    fake_python.chmod(0o755)
    call_log = tmp_path / "calls.log"
    script = f"""
set -Eeuo pipefail
GITHUB_REPOSITORY=owner/repo
attempt_exact_head_merge() {{ printf 'merge %s\\n' "$1" >> "$CALL_LOG"; }}
{_hold_recheck_function()}
if recheck_holds_before_merge 7; then
  attempt_exact_head_merge 7 deadbeef squash
fi
"""

    def calls(holds: dict[str, object]) -> list[str]:
        call_log.unlink(missing_ok=True)
        env = {
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "CALL_LOG": str(call_log),
            "FAKE_HOLDS_JSON": json.dumps(holds),
        }
        result = subprocess.run(
            ["bash", "-c", script], env=env, text=True, capture_output=True, check=False
        )
        assert result.returncode == 0, result.stdout + result.stderr
        return call_log.read_text(encoding="utf-8").splitlines()

    recheck = "python .github/scripts/factory_merge_guard.py holds --repo owner/repo --pr 7"
    assert calls({"held": []}) == [recheck, "merge 7"]
    assert calls({"held": ["factory:blocked"]}) == [recheck]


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


def test_a_hold_label_refuses_controller_authorization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A hold applied while a PR stays ready outranks the ready label."""
    ctrl = load_controller()
    head = "a" * 40
    monkeypatch.setattr(
        ctrl,
        "pr_json",
        lambda _pr: {
            "headRefOid": head,
            "headRefName": "factory/43-1-x",
            "labels": [{"name": "factory:ready"}, {"name": "factory:blocked"}],
        },
    )
    monkeypatch.setattr(ctrl, "outside_claim", lambda *_a: pytest.fail("a hold must refuse first"))

    assert ctrl.authorize_ready(1) == {
        "authorized": False,
        "head": head,
        "reason": "hold labels present: factory:blocked",
    }


def test_a_hold_label_refuses_the_mechanical_gate_before_mergeability(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The gate re-reads live labels, so a hold between probe and merge denies."""
    ctrl = load_controller()
    monkeypatch.setattr(
        ctrl,
        "pr_json",
        lambda _pr: {"labels": [{"name": "factory:ready"}, {"name": "factory:migration-wait"}]},
    )
    monkeypatch.setattr(
        ctrl,
        "poll_mergeable_gate",
        lambda *_a: pytest.fail("a hold must deny before the mergeability poll"),
    )

    result = ctrl.mechanical_merge_gate(1, "a" * 40)

    assert result["decision"] == "deny"
    assert result["reason"] == "hold labels present: factory:migration-wait"
