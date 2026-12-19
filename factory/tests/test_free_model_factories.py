"""Factory slots come from provider integrations, models from live catalogs."""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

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
    dispatcher = (ROOT.parent / ".github/workflows/fixed-model-factory-dispatch.yml").read_text()
    runner = (ROOT.parent / ".github/workflows/free-model-factory-run.yml").read_text()
    assert 'python3 "$slots" offer' in dispatcher
    assert "factory_worker_slots.py resolve" in runner
    assert "factory_runtime_model_select.py" in runner
    assert "factory_opencode_go.py" in runner
    assert "factory_kilo_catalog.py" in runner
    assert "Run continuous fixed-model factory session" in runner


def test_free_price_policy_is_not_a_model_selection_gate() -> None:
    """Model selection must not hard-gate on committed free-price policy text."""
    runner = (ROOT.parent / ".github/workflows/free-model-factory-run.yml").read_text()
    assert "Require Vercel model to remain zero-price" not in runner
    assert "selected-from-live-runtime-catalog" in runner


def test_release_post_session_lease_has_actions_write_permission() -> None:
    """The release_post_session_lease job needs actions: write to dispatch merge drain."""
    runner = (ROOT.parent / ".github/workflows/free-model-factory-run.yml").read_text()
    assert "release_post_session_lease:" in runner
    # The job should have permissions: actions: write in its permission block
    # Find the permissions block for this job (it's after permissions: and before steps:)
    job_start = runner.index("release_post_session_lease:")
    job_section = runner[job_start:job_start + 5000]  # Get enough context
    assert "permissions:" in job_section
    # Extract the permissions block
    perm_start = job_section.index("permissions:")
    perm_section = job_section[perm_start:perm_start + 500]
    assert "actions: write" in perm_section


def test_release_post_session_lease_dispatches_immediate_merge_drain() -> None:
    """After lease release, if PR is ready, dispatch merge drain immediately."""
    runner = (ROOT.parent / ".github/workflows/free-model-factory-run.yml").read_text()

    # Check for the immediate drain dispatch step
    assert "Dispatch immediate merge drain if PR is ready" in runner

    # Check that it only runs on success
    assert "needs.factory.result == 'success'" in runner

    # Check that it continues on error (recovery via scheduled drain)
    assert "continue-on-error: true" in runner

    # Check the workflow dispatch command
    assert "gh workflow run factory-ready-merge-drain.yml" in runner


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
