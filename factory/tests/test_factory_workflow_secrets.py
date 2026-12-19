"""Provider secret blocks in workflows derive from the provider registry.

Adding a provider edits the registry plus one generator run; these tests
fail when the reusable declarations or caller pass-throughs drift.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

FACTORY = Path(__file__).resolve().parents[1]
SCRIPT = FACTORY / "scripts" / "generate_factory_workflow_secrets.py"
SPEC = importlib.util.spec_from_file_location("generate_factory_workflow_secrets", SCRIPT)
assert SPEC and SPEC.loader
gen = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = gen
SPEC.loader.exec_module(gen)


def test_secret_blocks_match_registry_derivation() -> None:
    assert gen.drift() == {}


def test_derivation_excludes_anonymous_and_variable_sourced_credentials() -> None:
    registry = gen._load_registry()
    derived = gen.provider_secrets()
    for spec in registry.PROVIDERS.values():
        if spec.anonymous:
            assert spec.credential not in derived
        else:
            assert spec.credential in derived
    for _placeholder, name in registry.ENDPOINT_SUBSTITUTIONS:
        assert name not in derived


def test_caller_blocks_withhold_only_transitional_secrets() -> None:
    for workflow in ("fixed-model-factory-dispatch.yml", "free-model-factory-entry.yml"):
        declared = gen.expected_secrets(workflow, "reusable")
        passed = gen.expected_secrets(workflow, "caller")
        assert declared - passed == gen.WITHHELD_FROM_CALLERS
        assert passed < declared
