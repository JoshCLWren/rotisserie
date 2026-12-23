"""The actual leased work session replaces standalone model smoke calls."""

from pathlib import Path

import yaml
from tests.shell_split_support import entry_plus_modules

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT.parent / ".github/workflows/free-model-factory-run.yml"
SELECTOR = ROOT / ".github/scripts/factory_live_opencode.py"


def test_catalog_retry_is_bounded_once_per_pair_within_the_lease() -> None:
    """Each eligible pair is attempted at most once per assignment (#5280)."""
    worker = entry_plus_modules(ROOT / ".github/scripts/free-model-factory-worker.sh", "free-model-factory-worker")
    selector = worker.split("select_next_eligible_model() {", 1)[1].split("\n}\n", 1)[0]
    assert 'attempted_pairs+=("$pair")' in selector
    assert 'select_args+=(--attempted-pair "$pair")' in selector
    assert "(( $(remaining) > 540 )) || return 1" in selector
    assert "--exclusions-file" in selector


def test_actual_work_is_first_inference_for_all_factory_sources() -> None:
    workflow = yaml.safe_load(WORKFLOW.read_text())
    steps = workflow["jobs"]["factory"]["steps"]
    session_indices = [
        i for i, step in enumerate(steps)
        if step.get("name") == "Run continuous fixed-model factory session"
    ]
    assert len(session_indices) == 1
    session_index = session_indices[0]
    assert "free-model-factory-worker.sh" in steps[session_index]["run"]
    for step in steps[:session_index]:
        command = str(step.get("run") or "")
        assert "opencode run" not in command
        assert "kilo-auto-factory-run.sh" not in command
        assert "/chat/completions" not in command
        assert "KILO_AUTO_FREE_OK" not in command
        assert "FIXED_MODEL_OPENCODE_OK" not in command
    assert "steps.smoke.outputs" not in WORKFLOW.read_text()


def test_selected_catalog_model_flows_to_real_work_session() -> None:
    workflow = WORKFLOW.read_text()
    assert 'FACTORY_MODEL: ${{ steps.executor.outputs.model || steps.lane.outputs.model }}' in workflow
    assert 'FACTORY_RUNTIME_MODEL: ${{ steps.executor.outputs.runtime_model || steps.lane.outputs.runtime_model }}' in workflow


def test_selector_supports_per_run_exclusions_without_paid_fallback() -> None:
    source = SELECTOR.read_text()
    assert 'parser.add_argument("--attempted", action="append", default=[])' in source
    assert 'and model not in (attempted or set())' in source
    assert 'attempted=set(args.attempted)' in source


def test_reserved_exact_pairs_are_consumed_without_unreserved_failover() -> None:
    worker = entry_plus_modules(ROOT / ".github/scripts/free-model-factory-worker.sh", "free-model-factory-worker")
    selector = worker.split("select_next_eligible_model() {", 1)[1].split("\n}\n", 1)[0]
    assert 'FACTORY_RESERVED_MODE' in selector
    assert "No further reserved provider/model pairs" in selector
    reserved = selector.split('FACTORY_RESERVED_MODE:-none', 1)[1].split("else", 1)[0]
    assert "factory_model_failover.py" not in reserved


def test_executor_uses_the_trusted_reservation_and_fails_closed_without_one() -> None:
    text = WORKFLOW.read_text()
    text += (ROOT / ".github/scripts/free-model-factory-select-candidate.sh").read_text()
    assert "FACTORY_RESERVED_PAIRS" in text
    text += (ROOT / ".github/scripts/free-model-factory-reserve-models.sh").read_text()
    assert "reserved_pairs=$(jq -c '.pairs'" in text
    assert "reserved_exact=true" in text
    assert "no provider/model pair was reserved by trusted preparation" in text


def test_reserve_step_passes_json_outputs_via_env_not_shell_interpolation() -> None:
    text = WORKFLOW.read_text()
    assert '"${{ steps.prepare.outputs.exclusions }}"' not in text
    assert '"${{ steps.prepare.outputs.fleet_sources }}"' not in text
    assert '"${{ steps.prepare.outputs.review_authors' not in text
    assert "EXCLUSIONS_JSON: ${{ steps.prepare.outputs.exclusions }}" in text
    assert "FLEET_SOURCES_JSON: ${{ steps.prepare.outputs.fleet_sources }}" in text
    assert "REVIEW_AUTHORS_JSON: ${{ steps.prepare.outputs.review_authors" in text
