"""Factory slots come from provider integrations, models from live catalogs."""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

from tests.roster_dispatch_source import roster_dispatch_source

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".github/scripts"))
SLOTS = importlib.import_module("factory_worker_slots")


def test_no_model_roster_or_expected_worker_lock_is_committed() -> None:
    """Static roster and worker-lock files are not authoritative artifacts."""
    assert not (ROOT / ".github/free-model-factories.tsv").exists()
    assert not (ROOT / ".github/factory-expected-workers.json").exists()
    assert not (ROOT / ".github/factory-roster-snapshot.json").exists()


def test_provider_workers_have_stable_id_and_no_model_field() -> None:
    """Provider slots expose stable worker identities without model pins."""
    generated = SLOTS.slots({"FACTORY_SLOTS_PER_PROVIDER": "2"})
    assert len(generated) == len(SLOTS.sources()) * 2
    assert len({s.worker for s in generated}) == len(generated)
    assert all("model" not in s.as_record() for s in generated)


def test_dispatch_and_execution_share_dynamic_slot_registry() -> None:
    """Dispatch and execution both derive workers from the dynamic slot registry."""
    dispatcher = roster_dispatch_source()
    runner = (ROOT.parent / ".github/workflows/free-model-factory-run.yml").read_text()
    runner += (ROOT / ".github/scripts/free-model-factory-select-candidate.sh").read_text()
    assert 'python3 "$slots" offer' in dispatcher
    runner += (ROOT / ".github/scripts/free-model-factory-resolve-lane.sh").read_text()
    assert "factory_worker_slots.py resolve" in runner
    assert "factory_runtime_model_select.py" in runner
    assert "factory_opencode_go.py" in runner
    assert "factory_kilo_catalog.py" in runner
    assert "Run continuous fixed-model factory session" in runner


def test_free_price_policy_is_not_a_model_selection_gate() -> None:
    """Model selection must not hard-gate on committed free-price policy text."""
    runner = (ROOT.parent / ".github/workflows/free-model-factory-run.yml").read_text()
    runner += (ROOT / ".github/scripts/free-model-factory-select-candidate.sh").read_text()
    assert "Require Vercel model to remain zero-price" not in runner
    assert "selected-from-live-runtime-catalog" in runner


def test_factory_issue_pr_state_reconciler_dispatches_immediate_merge_drain() -> None:
    """Outside agent promotion dispatches merge drain immediately."""
    workflow = (ROOT.parent / ".github/workflows/factory-issue-pr-state-reconciler.yml").read_text()

    # Check for the immediate drain dispatch step
    assert "Dispatch immediate merge drain for promoted outside agent approval" in workflow

    # Check that it runs after promotion
    promote_idx = workflow.index("Make an outside agent's approved PR ready to merge")
    dispatch_idx = workflow.index("Dispatch immediate merge drain for promoted outside agent approval")
    assert promote_idx < dispatch_idx

    # Check that it only runs when promoted is true
    assert "steps.promote.outputs.promoted == 'true'" in workflow


def test_synchronize_event_disarms_auto_merge() -> None:
    """A new head via synchronize must disarm any attached auto-merge."""
    workflow = (ROOT.parent / ".github/workflows/factory-issue-pr-state-reconciler.yml").read_text()

    # Check for the disarm step on synchronize
    assert "Disarm auto-merge on synchronize" in workflow
    assert "github.event.action == 'synchronize'" in workflow
    assert "factory_merge_guard.py disarm" in workflow
