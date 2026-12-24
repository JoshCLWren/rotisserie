#!/usr/bin/env python3
"""Validate model-agnostic factory discovery and provider-derived worker identity.

No test or contract assumes a particular published model ID or worker roster.
Execution availability is proved only by a real worker run, not this validator.
"""
from __future__ import annotations

import importlib
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_SCRIPTS = ROOT / ".github" / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

_cred = importlib.import_module("factory_dispatch_credential_filter")
filter_workers = _cred.filter_workers
worker_sources = _cred.worker_sources
_cand = importlib.import_module("factory_provider_candidates")
discover = _cand.discover
PROVIDERS = importlib.import_module("factory_provider_registry").PROVIDERS
_slots = importlib.import_module("factory_worker_slots")
resolve = _slots.resolve
slot_count = _slots.slot_count
slots = _slots.slots
sources = _slots.sources

WORKFLOWS = ROOT.parent / ".github" / "workflows"


def _invokes_roster_script(workflow: str) -> bool:
    """Check the exact canonical workflow job and step without a YAML dependency."""
    jobs = re.findall(r"(?ms)^jobs:\n(.*?)(?=^[^ \t#\n]|\Z)", workflow)
    if len(jobs) != 1:
        return False
    dispatch = re.findall(r"(?ms)^  dispatch:\n(.*?)(?=^ {0,2}[^ \t#\n]|\Z)", jobs[0])
    if len(dispatch) != 1:
        return False
    steps = re.findall(r"(?ms)^    steps:\n(.*?)(?=^ {0,4}[^ \t#\n]|\Z)", dispatch[0])
    if len(steps) != 1:
        return False
    roster = re.findall(
        r"(?ms)^      - name: Resolve and dispatch fixed workers\n"
        r"(.*?)(?=^ {0,6}[^ \t#\n]|\Z)",
        steps[0],
    )
    if len(roster) != 1:
        return False
    return (
        re.findall(r"(?m)^        id:(.*)$", roster[0]) == [" dispatch_workers"]
        and re.findall(r"(?m)^        run:(.*)$", roster[0])
        == [" bash .github/scripts/factory-dispatch-roster-pass.sh"]
    )


def validate() -> None:
    source_names = sources()
    capacity = slot_count({"FACTORY_SLOTS_PER_PROVIDER": "2"})
    assert capacity == 2
    derived = slots({"FACTORY_SLOTS_PER_PROVIDER": "2"})
    assert len(derived) == capacity * len(source_names)
    assert len({item.worker for item in derived}) == len(derived)
    assert {item.source for item in derived} == set(source_names)
    assert all("model" not in item.as_record() for item in derived)
    assert all(resolve(item.worker, {"FACTORY_SLOTS_PER_PROVIDER": "2"}) == item for item in derived)
    def synthetic_rows(source: str) -> list[dict[str, object]]:
        # A free-route source accepts only the rows its provider marks free.
        suffix = ":free" if source in ("openrouter-free", "tokenharbor-free", "experiential-free", "routeway-free", "anyapi", "bazaarlink") else ""
        free = {"free_tier": True} if source == "runcrate-free" else {}
        if source == "requesty-free":
            free = {"pricing": {"prompt": "0", "completion": "0"}}
        if source == "blockrun":
            free = {"billing_mode": "free"}
        if source == "kilo-gateway":
            free = {"isFree": True}
        if source == "mixlayer":
            suffix = "-free"
        if source == "cheapllm-free":
            return [{"id": "deepseek-v4.1-flash-1017"}]
        if source == "gemini-free":
            return [{"id": "models/gemini-helium"}]
        if source == "meta":
            return [{"id": "muse-ember-1.1"}]
        return [
            {"id": f"synthetic/paid-model{suffix}", "pricing": {"prompt": "2", "completion": "4"}, **free},
            {"id": f"synthetic/unpriced-model{suffix}", **free},
        ]

    for source in PROVIDERS:
        rows = synthetic_rows(source)
        expected = {row["id"] for row in rows}
        result = discover(source, json.dumps({"data": rows}))
        assert result.status == "available", source
        assert {row.model for row in result.candidates} == expected, source
        provider = PROVIDERS[source].provider
        assert all(
            candidate.runtime_model == f"{provider}/{candidate.model}"
            for candidate in result.candidates
        )
    assert discover("opencode-free", "opencode/synthetic-model\n").candidates
    assert not discover("opencode-free", "other/synthetic-model\n").candidates
    assert worker_sources()
    some_source = next(iter(PROVIDERS))
    some_worker = next(item.worker for item in slots() if item.source == some_source)
    kept, deferred = filter_workers([some_worker], worker_sources(), {})
    assert kept == [] and len(deferred) == 1

    dispatch = (WORKFLOWS / "fixed-model-factory-dispatch.yml").read_text(encoding="utf-8")
    assert _invokes_roster_script(dispatch), "dispatcher does not invoke roster script"
    dispatch += (_SCRIPTS / "factory-dispatch-roster-pass.sh").read_text(encoding="utf-8")
    runner = (WORKFLOWS / "free-model-factory-run.yml").read_text(encoding="utf-8")
    entry = (WORKFLOWS / "free-model-factory-entry.yml").read_text(encoding="utf-8")
    assert "slots='.github/scripts/factory_worker_slots.py'" in dispatch, (
        "dispatcher lacks slot registry declaration"
    )
    assert 'python3 "$slots" offer' in dispatch
    assert "factory_dispatch_credential_filter.py filter" in dispatch
    assert "factory_source_budget.py filter" in dispatch
    assert 'assign --worker "$worker"' in dispatch
    assert dispatch.index("factory_dispatch_credential_filter.py filter") < dispatch.rindex(
        'dispatch_assigned_worker "$worker"'
    )
    selection_script = (
        ROOT / ".github/scripts/free-model-factory-select-candidate.sh"
    ).read_text(encoding="utf-8")
    prepare_path = ".github/scripts/free-model-factory-validate-assignment.sh"
    prepare_step = runner.split("id: prepare", 1)[1].split("- name:", 1)[0]
    assert f"run: bash {prepare_path}" in prepare_step
    preparation = (ROOT / prepare_path).read_text(encoding="utf-8")
    runner_with_prepare = runner + preparation
    runner_with_selection = runner_with_prepare + selection_script
    assert 'factory_worker_slots.py resolve' in runner
    assert "factory_runtime_model_select.py" in runner_with_selection
    assert "factory_published_model_catalog.py" in runner_with_selection
    assert "factory_opencode_go.py" in runner_with_selection
    assert "OPENCODE_GO_CLIENT_ID: ${{ secrets.OPENCODE_GO_CLIENT_ID }}" in runner
    assert "factory_opencode_go_oidc.sh" in runner
    assert "id-token: write" in entry
    assert "factory_kilo_catalog.py" in runner_with_selection
    # Validate a manually pinned model against the worker's real provider in
    # addition to the two established resolution checks.
    assert runner_with_prepare.count('factory_worker_slots.py resolve --worker "$FACTORY_WORKER"') == 3
    assert "Operator-pinned provider differs from leased worker" in runner_with_selection
    assert "factory_manual_model.py" in runner_with_selection
    assert "Exact requested model could not be selected; no provider fallback" in (
        runner_with_selection
    )
    assert "[0-9]{0,2}" not in runner_with_selection
    assert "Require Vercel model to remain zero-price" not in runner_with_selection
    assert "selected-from-live-runtime-catalog" in runner_with_selection
    assert "group: fixed-model-factory-${{ inputs.worker }}" in runner
    assert "cancel-in-progress: false" in runner
    assert "uses: ./.github/workflows/free-model-factory-run.yml" in entry
    assert "secrets: inherit" in entry

    registry = (ROOT / ".github/scripts/factory_provider_registry.py").read_text(encoding="utf-8")
    assert "explicit_models" not in registry
    print(
        json.dumps({
            "providers": len(source_names),
            "registered_catalog_providers": len(PROVIDERS),
            "synthetic_workers_validated": len(derived),
            "runtime_model_inventory_pinned": False,
        }, sort_keys=True)
    )


if __name__ == "__main__":
    validate()
