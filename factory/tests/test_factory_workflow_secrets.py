"""Provider secret blocks in workflows derive from the provider registry.

Adding a provider edits the registry plus one generator run; these tests
fail when the reusable declarations or caller pass-throughs drift.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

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


def _caller_with_duplicate(tmp_path: Path) -> Path:
    source = FACTORY / "install" / "callers" / "fixed-model-factory-dispatch.yml"
    lines = source.read_text(encoding="utf-8").split("\n")
    entry = next(line for line in lines if line.startswith("      AION_API_KEY:"))
    lines.insert(lines.index(entry) + 1, entry)
    target = tmp_path / "fixed-model-factory-dispatch.yml"
    target.write_text("\n".join(lines), encoding="utf-8")
    return target


def test_duplicate_secret_keys_fail_check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = _caller_with_duplicate(tmp_path)
    monkeypatch.setattr(gen, "TARGETS", ((target, "caller"),))
    with pytest.raises(ValueError, match="duplicate"):
        gen.drift()
    assert gen.main(["--check"]) == 1


def test_duplicate_secret_keys_refuse_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = _caller_with_duplicate(tmp_path)
    before = target.read_text(encoding="utf-8")
    monkeypatch.setattr(gen, "TARGETS", ((target, "caller"),))
    with pytest.raises(ValueError, match="duplicate"):
        gen.write_blocks()
    assert target.read_text(encoding="utf-8") == before
    assert gen.main(["--write"]) == 1
    assert target.read_text(encoding="utf-8") == before


def test_render_rejects_duplicate_reusable_keys() -> None:
    path = FACTORY.parent / ".github" / "workflows" / "free-model-factory-run.yml"
    block = [
        "      AION_API_KEY:",
        "        required: false",
        "      AION_API_KEY:",
        "        required: false",
    ]
    with pytest.raises(ValueError, match="duplicate"):
        gen.render_block(path, "reusable", block)


def test_caller_blocks_withhold_only_transitional_secrets() -> None:
    for workflow in ("fixed-model-factory-dispatch.yml", "free-model-factory-entry.yml"):
        declared = gen.expected_secrets(workflow, "reusable")
        passed = gen.expected_secrets(workflow, "caller")
        assert declared - passed == gen.WITHHELD_FROM_CALLERS
        assert passed < declared
