"""Fail-closed tested-tree equivalence for main-push CI reuse (#891)."""

import importlib.util
import sys
from pathlib import Path
from typing import Any, cast

SCRIPT = Path("scripts/tested_tree_equivalence.py")
spec = importlib.util.spec_from_file_location("tested_tree_equivalence", SCRIPT)
assert spec and spec.loader
module: Any = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)

LANDED = "a" * 40
TREE = "b" * 40
PARENT = "c" * 40
HEAD = "d" * 40


def receipt(**overrides: object) -> object:
    facts = {
        "pr_number": 880,
        "merged": True,
        "base_ref": "main",
        "merge_commit_sha": LANDED,
        "head_sha": HEAD,
        "suite_base_sha": PARENT,
        "suite_head_sha": HEAD,
        "checks": {name: "success" for name in module.REQUIRED_CHECKS},
        "reconstructed_tree": TREE,
    }
    facts.update(overrides)
    return module.Receipt(**facts)


def decide(candidate: object) -> tuple[bool, str]:
    result = module.evaluate(candidate, landed_sha=LANDED, landed_tree=TREE, landed_parent=PARENT)
    return cast("tuple[bool, str]", result)


def test_verified_same_tree_reuses_evidence() -> None:
    ok, _ = decide(receipt())
    assert ok


def test_changed_tree_runs_full_ci() -> None:
    ok, reason = decide(receipt(reconstructed_tree="e" * 40))
    assert not ok and "tree differs" in reason


def test_unmerged_or_wrong_base_runs_full_ci() -> None:
    assert not decide(receipt(merged=False))[0]
    assert not decide(receipt(base_ref="release"))[0]


def test_landed_commit_must_be_the_merge_result() -> None:
    assert not decide(receipt(merge_commit_sha="e" * 40))[0]


def test_stale_base_suite_runs_full_ci() -> None:
    # CI ran before main moved; the tested synthetic merge is not proven
    # to be the tree that landed.
    ok, reason = decide(receipt(suite_base_sha="e" * 40))
    assert not ok and "landed base" in reason
    assert not decide(receipt(suite_base_sha=None))[0]


def test_head_mismatch_runs_full_ci() -> None:
    assert not decide(receipt(suite_head_sha="e" * 40))[0]


def test_missing_red_or_partial_checks_run_full_ci() -> None:
    for conclusion in (None, "failure", "cancelled", "in_progress", "skipped"):
        checks = {name: "success" for name in module.REQUIRED_CHECKS}
        if conclusion is None:
            del checks["Factory runtime 1"]
        else:
            checks["Factory runtime 1"] = conclusion
        assert not decide(receipt(checks=checks))[0], conclusion


def test_required_checks_exist_in_ci_workflow() -> None:
    workflow = Path(".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert "Python ${{ matrix.python-version }}" in workflow
    assert '"3.14"' in workflow
    assert "Factory runtime ${{ matrix.shard }}" in workflow
    assert "shard: [0, 1]" in workflow
    assert "Model trailer provenance" in workflow


def test_main_push_gate_is_fail_closed_and_read_only() -> None:
    workflow = Path(".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert "tested-tree:" in workflow
    assert "if: github.event_name == 'push'" in workflow
    assert "pull-requests: read" in workflow
    assert "checks: read" in workflow
    assert "write" not in workflow.split("tested-tree:", 1)[1].split("\n  rotisserie-core:", 1)[0]
    # Heavy jobs run unless the gate verified reuse; a skipped gate
    # (pull request, dispatch) must never skip them.
    assert workflow.count("needs: tested-tree") == 2
    assert workflow.count("needs.tested-tree.outputs.reuse != 'true'") == 2
