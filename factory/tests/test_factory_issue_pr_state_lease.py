"""Regression coverage for outside label claims in issue-state reconciliation."""

from __future__ import annotations

import importlib.util
import itertools
import json
import re
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType

import pytest
from tests.workflow_files import adopter_view

SCRIPTS = Path(__file__).resolve().parents[1] / ".github" / "scripts"
WORKFLOW = Path("../.github/workflows/factory-issue-pr-state-reconciler.yml")
POLICY_SCRIPT = SCRIPTS / "factory_issue_pr_state_policy.py"

EXTERNAL_CLAIM = [
    "factory",
    "factory:claimed",
    "via:chatgpt/gpt-6.2-astra",
    "needs-frontier",
]
# Every label the reconciler treats as an owner, plus stages that never are one.
OWNER_LABELS = (
    "factory:claimed",
    "factory:local",
    "factory:unowned",
    "factory:7",
    "factory:42",
)
JQ_TARGET_RE = re.compile(
    r'target="\$\(jq -c --arg stage "\$stage" \'(?P<program>.*?)\' <<< "\$labels"\)"',
    re.S,
)


def _load_module(name: str, path: Path) -> ModuleType:
    """Load a factory script as a module from its on-disk path."""
    existing = sys.modules.get(name)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _policy() -> ModuleType:
    """Load issue-state policy after work-policy is importable."""
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    _load_module("factory_work_policy", SCRIPTS / "factory_work_policy.py")
    return _load_module("factory_issue_pr_state_policy", POLICY_SCRIPT)


def _replace_issue_state_body(workflow: str) -> str:
    """Return the bash replace_issue_state writer from the workflow file."""
    start = workflow.index("replace_issue_state() {")
    end = workflow.index("reconcile_issue() {", start)
    return workflow[start:end]


def _target_labels(workflow: str, labels: list[str], stage: str = "claimable") -> list[str]:
    """Run the workflow's real jq owner rewrite over a label set."""
    if shutil.which("jq") is None:
        pytest.skip("jq is required by the reconciler workflow")
    match = JQ_TARGET_RE.search(_replace_issue_state_body(workflow))
    assert match is not None, "the writer must compute its target labels with jq"
    result = subprocess.run(
        ["jq", "-c", "--arg", "stage", stage, match.group("program")],
        input=json.dumps(labels),
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(result.stdout)


def _iso_timestamp(epoch: int) -> str:
    """Return a GitHub-style UTC timestamp for an epoch."""
    return datetime.fromtimestamp(epoch, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _issue_payload(labels: list[str], updated_at: str | None) -> dict[str, object]:
    """Build the decoded issue shape consumed by the lease policy."""
    return {"labels": [{"name": label} for label in labels], "updated_at": updated_at}


def test_external_claim_is_held_while_fresh() -> None:
    """A fresh ChatGPT/Astra label claim must survive the history sweep."""
    policy = _policy()
    now = 1_800_000_000

    for labels in (EXTERNAL_CLAIM, [*EXTERNAL_CLAIM, "factory:unowned"]):
        assert policy.lease_action_for_issue(
            _issue_payload(labels, _iso_timestamp(now - 5)),
            now_epoch=now,
        ) == policy.LEASE_ACTION_HOLD_EXTERNAL


def test_external_claim_with_unknown_activity_is_held() -> None:
    """Missing freshness evidence is unknown, not stale, so an outside claim holds."""
    policy = _policy()

    assert policy.lease_action_for_issue(
        _issue_payload(EXTERNAL_CLAIM, None),
        now_epoch=1_800_000_000,
    ) == policy.LEASE_ACTION_HOLD_EXTERNAL


def test_provably_stale_external_claim_falls_through_to_history() -> None:
    """The crash-only TTL still lets an abandoned outside claim expire."""
    policy = _policy()
    now = 1_800_000_000
    ttl = sys.modules["factory_work_policy"].LOCAL_LEASE_TTL_SECONDS
    labels = [*EXTERNAL_CLAIM, "factory:building"]

    assert policy.lease_action_for_issue(
        _issue_payload(labels, _iso_timestamp(now - ttl - 1)),
        now_epoch=now,
    ) == policy.LEASE_ACTION_RECONCILE
    # Exactly at the TTL is not yet stale.
    assert policy.lease_action_for_issue(
        _issue_payload(labels, _iso_timestamp(now - ttl)),
        now_epoch=now,
    ) == policy.LEASE_ACTION_HOLD_EXTERNAL


def test_external_claim_with_numbered_owner_stays_ambiguous() -> None:
    """Two active owners are reported, never guessed away."""
    policy = _policy()

    assert policy.lease_action_for_issue(
        _issue_payload([*EXTERNAL_CLAIM, "factory:7"], _iso_timestamp(1_799_999_000)),
        now_epoch=1_800_000_000,
    ) == policy.LEASE_ACTION_HOLD_AMBIGUOUS


def test_claimed_with_local_via_is_not_an_external_owner() -> None:
    """Local claim requests stay on the local lane's factory:local lease path."""
    policy = _policy()

    assert policy.lease_action_for_issue(
        _issue_payload(
            ["factory", "factory:claimed", "via:local/llama"],
            _iso_timestamp(1_799_999_000),
        ),
        now_epoch=1_800_000_000,
    ) == policy.LEASE_ACTION_RECONCILE


def test_stale_external_claim_rewrite_removes_claimed_before_unowned() -> None:
    """A released outside claim must not keep factory:claimed beside unowned."""
    target = _target_labels(adopter_view(WORKFLOW.name), EXTERNAL_CLAIM)

    assert "factory:claimed" not in target
    assert target.count("factory:unowned") == 1
    assert "via:chatgpt/gpt-6.2-astra" in target
    assert "needs-frontier" in target


def test_no_owner_label_combination_yields_two_owners() -> None:
    """Every rewrite leaves exactly one owner label, whatever the input had."""
    workflow = adopter_view(WORKFLOW.name)

    for size in range(len(OWNER_LABELS) + 1):
        for combo in itertools.combinations(OWNER_LABELS, size):
            for via in ([], ["via:chatgpt/gpt-6.2-astra"], ["via:local/llama"]):
                for stage in ("claimable", "factory:review"):
                    target = _target_labels(
                        workflow, ["factory", *combo, *via], stage
                    )
                    owners = [label for label in target if label in OWNER_LABELS]
                    assert len(owners) == 1, (combo, via, stage, target)
