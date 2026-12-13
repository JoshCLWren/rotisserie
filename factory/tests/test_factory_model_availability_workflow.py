"""The on-demand availability workflow and its adopter caller."""

from __future__ import annotations

from pathlib import Path

import yaml

FACTORY = Path(__file__).resolve().parents[1]
REPO = FACTORY.parent
WORKFLOW = REPO / ".github" / "workflows" / "factory-model-availability.yml"
CALLER = FACTORY / "install" / "callers" / "factory-model-availability.yml"


def test_reusable_workflow_takes_models_and_providers_and_is_dispatchable() -> None:
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    trigger = workflow.get("on", workflow.get(True))
    assert set(trigger) == {"workflow_call"}
    inputs = trigger["workflow_call"]["inputs"]
    assert set(inputs) == {"providers", "models"}
    secrets = trigger["workflow_call"]["secrets"]
    assert {"OPENCODE_API_KEY", "OPENCODE_ZEN_API_KEY", "FACTORY_TURSO_URL"} <= set(secrets)
    assert "schedule" not in trigger


def test_workflow_runs_the_probe_once_and_keeps_the_artifact() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "factory_model_availability.py observe" in text
    assert "--json factory-model-availability.json" in text
    assert "name: factory-model-availability" in text
    assert "secrets.OPENCODE_API_KEY || secrets.OPENCODE_ZEN_API_KEY" in text
    assert "::add-mask::" in text
    assert "FACTORY_STATE_REQUIRED" in text


def test_adopter_caller_offers_a_manual_run_with_the_expected_inputs() -> None:
    caller = yaml.safe_load(CALLER.read_text(encoding="utf-8"))
    trigger = caller.get("on", caller.get(True))
    assert set(trigger) == {"workflow_dispatch"}
    assert set(trigger["workflow_dispatch"]["inputs"]) == {"providers", "models"}
    job = caller["jobs"]["rotisserie"]
    assert job["uses"].endswith("/.github/workflows/factory-model-availability.yml@main")
    assert set(job["secrets"]) == {
        "OPENCODE_API_KEY",
        "OPENCODE_ZEN_API_KEY",
        "FACTORY_TURSO_URL",
        "FACTORY_TURSO_TOKEN",
    }
    assert "concurrency" in caller
