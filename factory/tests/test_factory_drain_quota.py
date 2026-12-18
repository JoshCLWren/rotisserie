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
    return {"resources": {key: {"remaining": value, "reset": 1797626616}
                          for key, value in (("core", core), ("graphql", graphql))}}


@pytest.mark.parametrize(
    ("workflow", "reader", "ok"),
    [(balances(4042, 12), balances(0, 17), False),
     (balances(4042, 0), balances(5000, 5000), False),
     (balances(50, 10), balances(15, 10), True)],
)
def test_drain_checks_both_actual_credentials(workflow, reader, ok):
    seen = []

    def run(argv, *, env, **kwargs):
        assert argv == ["/real/gh", "api", "rate_limit"]
        role = env["GH_TOKEN"]
        seen.append(role)
        return SimpleNamespace(stdout=json.dumps({"W": workflow, "R": reader}[role]))

    env = {"GH_TOKEN": "W", "READ_TOKEN": "R", "FACTORY_REAL_GH": "/real/gh"}
    lines, allowed = quota.check(env, run)
    assert seen == ["W", "R"] and allowed is ok
    assert len(lines) == 4
    assert all("reset 2026-12-18T20:43:36+00:00" in line for line in lines)


def test_without_reader_only_workflow_is_probed_and_missing_data_is_not_green():
    seen = []
    def run(argv, *, env, **kwargs):
        seen.append(env["GH_TOKEN"])
        return SimpleNamespace(stdout='{"resources":{}}')

    with pytest.raises(quota.BudgetUnavailable, match="workflow"):
        quota.check({"GH_TOKEN": "W", "FACTORY_REAL_GH": "/real/gh"}, run)
    assert seen == ["W"]


def test_gate_precedes_inventory_and_quota_defer_stops_before_reconcile():
    workflow = (ROOT / ".github/workflows/factory-ready-merge-drain.yml").read_text()
    sweep = workflow.index("factory_post_merge_closure.py --sweep")
    assert workflow.index("factory_drain_quota.py") < sweep
    start = workflow.index("Reconcile serialized migration finalization lane")
    end = workflow.index("Recover held or missing workflow runs", start)
    assert 'github_api_rate_limit' in workflow[start:end] and "exit 1" in workflow[start:end]
    assert end < workflow.index("Reconcile factory auto-merge requests")
