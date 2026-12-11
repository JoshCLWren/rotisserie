"""Exact redlining must not silently pick a different model through project settings."""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".github/scripts"))

from factory_model_redline import RedlineUnavailable, exact_free, pin_config
from factory_redline_project import check_project

RUNTIME = "opencode-go/demo"


def test_project_accepts_prose_and_same_model(tmp_path):
    (tmp_path / "opencode.json").write_text(json.dumps({"model": RUNTIME, "instructions": ["AGENTS.md"]}))
    agents = tmp_path / ".opencode/agents"
    agents.mkdir(parents=True)
    (agents / "review.md").write_text("---\nmode: primary\npermission:\n  edit: deny\n---\nBe precise.")
    check_project(RUNTIME, tmp_path, system=tmp_path / "managed")


@pytest.mark.parametrize("contents", [
    '{"model":"opencode-go/paid"}', '{"agents":{"compaction":{"model":"paid"}}}',
    '{"providers":{"opencode-go":{"settings":{"baseURL":"example"}}}}',
    '{/* unsafe to guess JSONC semantics */ "model":"paid"}',
])
def test_project_never_guesses_route_overrides(tmp_path, contents):
    (tmp_path / "opencode.jsonc").write_text(contents)
    with pytest.raises(ValueError):
        check_project(RUNTIME, tmp_path, system=tmp_path / "managed")


@pytest.mark.parametrize("front", [
    'model: opencode-go/paid', '"m\\u006fdel": foreign',
    '<<: *inherited', 'description: |\n  model', 'mode: primary\nalias: &paid x',
])
def test_unrecognized_yaml_frontmatter_fails_closed(tmp_path, front):
    agents = tmp_path / ".opencode/agents"
    agents.mkdir(parents=True)
    (agents / "compaction.md").write_text(f"---\n{front}\n---\n")
    with pytest.raises(ValueError):
        check_project(RUNTIME, tmp_path, system=tmp_path / "managed")


def test_supports_only_a_concrete_openrouter_variant_with_complete_free_prices():
    def cat(model, **pricing):
        return {"data": [{"id": model, "pricing": pricing, "supported_parameters": ["tools"]}]}
    model = "vendor/model:free"
    assert exact_free("openrouter-free", "openrouter/" + model, cat(model, prompt=0, completion=0)) == (
        model, "openrouter/" + model
    )
    for catalog in [cat(model, prompt=0), cat(model, prompt=0, completion=0, image=1),
                    cat("openrouter/free", prompt=0, completion=0)]:
        with pytest.raises(RedlineUnavailable):
            exact_free("openrouter-free", model, catalog)
    with pytest.raises(RedlineUnavailable):
        exact_free("runcrate-free", "vendor/demo-free", {"data": [{"id": "demo", "free_tier": True}]})


def test_redline_config_closes_auxiliary_routes_without_loosening_denies():
    deny = {"action": "provider.use", "resource": "opencode-go", "effect": "deny"}
    foreign = {"action": "provider.use", "resource": "paid", "effect": "allow"}
    config = pin_config({"policies": [deny, foreign], "agents": {"custom": {"disabled": True}}}, RUNTIME)
    assert config["model"] == RUNTIME
    assert all(config["agents"][name]["model"] == RUNTIME for name in ("title", "summary", "compaction", "custom"))
    assert config["agents"]["custom"]["disabled"] is True
    assert deny in config["policies"] and foreign not in config["policies"]
    assert {"action": "websearch.use", "resource": "*", "effect": "deny"} in config["policies"]
    assert {"action": "tool.use", "resource": "subagent:*", "effect": "deny"} in config["policies"]
