"""Stale recovery must not spend money on an unbounded provider request."""

from __future__ import annotations

import copy
import importlib.util
import sys
from pathlib import Path
from typing import Any

import pytest

FACTORY = Path(__file__).resolve().parents[1]
SCRIPTS = FACTORY / ".github" / "scripts"
for entry in (str(FACTORY / "scripts"), str(SCRIPTS)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

SPEC = importlib.util.spec_from_file_location("stale_budget_guard", SCRIPTS / "stale_pr_decay.py")
assert SPEC is not None and SPEC.loader is not None
module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(module)


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize(("key", "budget", "reason"), [
    ("", "1", "missing dedicated Jev key"),
    ("test-only", "0", "selective Jev budget not authorized"),
    ("test-only", "invalid", "selective Jev budget not authorized"),
    ("test-only", "1", "Jev cannot enforce a pre-request spending cap"),
])
def test_stale_recovery_preserves_every_pr_without_provider_calls(
    monkeypatch: pytest.MonkeyPatch, dry_run: bool, key: str, budget: str, reason: str,
) -> None:
    # Nine stale PRs formerly triggered two separately budgeted batches.
    prs = [
        {
            "number": n, "state": "OPEN", "createdAt": "2026-01-01T00:00:00Z",
            "headRefName": f"factory/6-{n}-work", "headRefOid": "a" * 40,
            "labels": [{"name": "factory"}, {"name": "factory:changes-requested"}],
        }
        for n in range(100, 109)
    ]
    original = copy.deepcopy(prs)
    monkeypatch.setenv("OPENROUTER_JEV_API_KEY", key)
    monkeypatch.setenv("FACTORY_JEV_SELECTIVE_BUDGET_CENTS", budget)
    monkeypatch.setenv("FACTORY_JEV_SELECTIVE", "1")
    monkeypatch.setattr(module, "get_staleness_baseline", lambda *a, **k: {"threshold_seconds": 90})
    monkeypatch.setattr(module, "get_pr_comments", lambda _n: [])

    def forbid(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("stale recovery attempted an uncapped request or a GitHub mutation")

    monkeypatch.setattr("factory_jev_shadow.urlopen", forbid)
    monkeypatch.setattr(module, "run_gh", forbid)
    rows = module.process_stale_prs(prs=prs, now_epoch=1_800_000_000, dry_run=dry_run)
    assert [row["pr"] for row in rows] == list(range(100, 109))
    assert all(row["status"] == "stale-preserved" for row in rows)
    assert all(row["jev"] == {"status": "unavailable", "reason": reason} for row in rows)
    assert prs == original
