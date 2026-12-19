"""Selective Jev stale-PR advice stays bounded, normalized and gated."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / ".github" / "scripts"
ROOT_SCRIPTS = REPO_ROOT / "scripts"
for entry in (str(ROOT_SCRIPTS), str(SCRIPTS)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

SPEC = importlib.util.spec_from_file_location("stale_pr_jev_test", SCRIPTS / "stale_pr_jev.py")
assert SPEC is not None and SPEC.loader is not None
module = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = module
SPEC.loader.exec_module(module)


def make_pr(number: int, *, body: str = "") -> dict[str, Any]:
    return {
        "number": number,
        "title": "Unfinished work",
        "body": body,
        "state": "OPEN",
        "headRefName": f"factory/6-{number}-{number}-work",
        "headRefOid": "a" * 40,
        "mergeStateStatus": "CLEAN",
        "labels": [{"name": "factory"}, {"name": "factory:changes-requested"}],
    }


def test_stale_jev_requires_authorized_budget_and_makes_no_unauthorized_call() -> None:
    """Routine stale recovery stays deterministic without an explicit budget."""
    prs = [make_pr(4790, body="Unfinished migration.")]

    def forbidden(_payload: dict[str, Any], _key: str) -> dict[str, Any]:
        raise AssertionError("called paid provider without selective budget")

    decisions = module.consult_jev_on_aged_prs(
        prs, "test-jev-key", client=forbidden, budget_cents=0
    )
    assert decisions[4790]["status"] == "unavailable"
    assert decisions[4790]["reason"] == "selective Jev budget not authorized"
    payloads: list[dict[str, Any]] = []

    def jev(payload: dict[str, Any], _key: str) -> dict[str, Any]:
        payloads.append(payload)
        return {
            "model": module.JEV_MODEL,
            "usage": {"cost": 0.0001},
            "answers": {
                "closure_4790": {
                    "type": "choice", "choice": "preserve",
                    "confidence": 0.95,
                    "probabilities": {"preserve": 0.95, "closure_review": 0.05},
                },
            },
        }

    allowed = module.consult_jev_on_aged_prs(
        prs, "test-jev-key", client=jev, budget_cents=100
    )
    assert allowed[4790]["status"] == "preserve"
    state = payloads[0]["state"]["prs"]["pr_4790"]
    assert "body" not in state and "title" not in state
    assert set(state) == {"pr", "head", "merge_state", "labels"}
