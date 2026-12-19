"""The merge drain stops before consuming a spent installation's quota."""

from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "factory/.github/scripts"))
quota = importlib.import_module("factory_drain_quota")


def balances(core, graphql):
    return {
        "resources": {
            key: {"remaining": value, "reset": 1797626616}
            for key, value in (("core", core), ("graphql", graphql))
        }
    }


def probe(credential_env, responses):
    seen = []

    def run(argv, *, env, **kwargs):
        assert argv == ["/real/gh", "api", "rate_limit"]
        token = env["GH_TOKEN"]
        seen.append(token)
        return SimpleNamespace(stdout=json.dumps(responses[token]))

    env = {"GH_TOKEN": "W", "FACTORY_REAL_GH": "/real/gh", **credential_env}
    lines, allowed = quota.check(env, run)
    return lines, allowed, seen


@pytest.mark.parametrize(
    ("workflow", "reader", "ok"),
    [
        (balances(4042, 12), balances(0, 17), False),
        (balances(4042, 12), balances(17, 0), False),
        (balances(4042, 0), balances(5000, 5000), False),
        (balances(50, 10), balances(15, 10), True),
    ],
)
def test_drain_checks_workflow_and_enabled_reader_rest_and_graphql(workflow, reader, ok):
    lines, allowed, seen = probe({"FACTORY_READ_TOKEN": "R"}, {"W": workflow, "R": reader})

    assert seen == ["W", "R"] and allowed is ok
    assert len(lines) == 4
    assert all("reset 2026-12-18T20:43:36+00:00" in line for line in lines)


def test_minted_but_disabled_reader_is_not_probed():
    lines, allowed, seen = probe({"READ_TOKEN": "R"}, {"W": balances(15, 20)})

    assert seen == ["W"] and allowed
    assert len(lines) == 2


@pytest.mark.parametrize("core", [0, 20])
def test_configured_recovery_merge_credential_uses_its_own_rest_budget(core):
    lines, allowed, seen = probe(
        {"PR_REBASE_TOKEN": "O"}, {"W": balances(15, 17), "O": balances(core, 0)},
    )

    assert seen == ["W", "O"] and allowed is (core > 0)
    assert lines[-1].startswith(f"recovery/merge.core: {core} remaining")
    assert not any("recovery/merge.graphql" in line for line in lines)


def test_missing_workflow_budget_data_is_not_green():
    with pytest.raises(quota.BudgetUnavailable, match="workflow: missing core budget"):
        probe({}, {"W": {"resources": {}}})


def test_gate_uses_verified_reader_and_operator_before_inventory():
    workflow = (ROOT / ".github/workflows/factory-ready-merge-drain.yml").read_text()
    reader = workflow.index('echo "FACTORY_READ_TOKEN=$READ_TOKEN"')
    enabled = workflow.index('echo "enabled=true" >> "$GITHUB_OUTPUT"')
    gate = workflow.index("Verify merge drain API budgets")
    script = workflow.index("factory_drain_quota.py", gate)
    sweep = workflow.index("factory_post_merge_closure.py --sweep")

    assert reader < enabled < gate < script < sweep
    assert "id: verify_reader" in workflow[workflow.index("Verify and enable read-only"):reader]
    assert "exit 0" in workflow[workflow.index("staying on the workflow token"):reader]
    assert (
        "FACTORY_READ_TOKEN: ${{ steps.verify_reader.outputs.enabled == 'true'"
        " && steps.read_token.outputs.token || '' }}"
    ) in workflow[gate:script]
    assert "PR_REBASE_TOKEN: ${{ secrets.PR_REBASE_TOKEN }}" in workflow[gate:script]


def test_migration_quota_defer_stops_before_recovery_or_reconcile():
    workflow = (ROOT / ".github/workflows/factory-ready-merge-drain.yml").read_text()
    start = workflow.index("Reconcile serialized migration finalization lane")
    end = workflow.index("Recover held or missing workflow runs", start)

    assert "github_api_rate_limit" in workflow[start:end] and "exit 1" in workflow[start:end]
    assert end < workflow.index("Reconcile factory auto-merge requests")
