"""Shared fake GitHub PR and controller loader for reconciliation tests."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType
from typing import Any

SCRIPTS = Path(__file__).resolve().parents[1] / ".github" / "scripts"
HEAD = "a" * 40
PR_NUMBER = 2001


def load_review_controller() -> ModuleType:
    """Load the hyphenated review controller as a testable module."""
    path = SCRIPTS / "factory-review-controller.py"
    spec = importlib.util.spec_from_file_location("factory_review_controller_ci", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def ci_pr_payload() -> dict[str, Any]:
    """Build one unowned PR parked in the CI stage."""
    return {
        "state": "OPEN",
        "isDraft": False,
        "mergeable": "MERGEABLE",
        "headRefOid": HEAD,
        "headRefName": f"factory/43-{PR_NUMBER}-opencode-free",
        "body": f"Closes #{PR_NUMBER}.\n\nWorker: opencode-free-model-factory-43\n",
        "labels": [
            {"name": "factory"},
            {"name": "factory:unowned"},
            {"name": "factory:ci"},
        ],
    }
