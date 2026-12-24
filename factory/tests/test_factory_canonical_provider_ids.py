"""Provider integrations carry endpoints, not lists of permitted model IDs."""

from __future__ import annotations

import contextlib
import importlib.util
import sys
from pathlib import Path

import pytest

REGISTRY_PATH = Path(".github/scripts/factory_provider_registry.py")


@contextlib.contextmanager
def _isolated_registry_module():
    """Load the provider registry script as an isolated module, restoring ``sys.modules``.

    The private ``factory_provider_registry_under_test`` module entry is restored
    (or removed) on exit; the live runtime registry entry is never replaced. ``factory_worker_slots`` binds the registry ``PROVIDERS`` dict at
    import time, and ``worker_delivery_role`` reads that binding, so a leftover
    replacement module changes unrelated tests on the same xdist worker depending
    on import order (``test_worker_delivery_role_reads_the_source_marker`` in
    ``test_factory_manual_model_dispatch.py``).
    """
    spec = importlib.util.spec_from_file_location("factory_provider_registry_under_test", REGISTRY_PATH)
    assert spec is not None and spec.loader is not None
    previous = sys.modules.get(spec.name)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
        yield module
    finally:
        if previous is None:
            sys.modules.pop(spec.name, None)
        else:
            sys.modules[spec.name] = previous


@pytest.fixture(scope="module")
def registry():
    """Provider registry module isolated for this module's tests (see the helper)."""
    with _isolated_registry_module() as module:
        yield module


def test_registry_fixture_does_not_replace_runtime_registry(registry):
    import factory_provider_registry

    assert registry is not factory_provider_registry
    assert registry.PROVIDERS is not factory_provider_registry.PROVIDERS


def test_every_provider_preserves_discovered_id(registry):
    for source, provider in registry.PROVIDERS.items():
        model = "synthetic-upstream/model-v1"
        env = {provider.credential: "secret", **dict.fromkeys(provider.additional_credentials, "account")}
        resolution = registry.resolve(source, model, env)
        assert resolution["runtime_model"] == f"{provider.provider}/{model}"
        assert resolution["configured"]
        assert resolution["branch_suffix"] == source
        assert resolution["configure_adapter"]
        config = registry.compatible_config(source, model, env)["providers"][provider.provider]
        assert config["models"][model]["modelID"] == model
        assert "secret" not in str(config)
        assert config["env"] == [provider.credential]


def test_vendor_qualified_model_id_is_not_renamed(registry):
    env = {"NVIDIA_API_KEY": "secret"}
    model = "synthetic-vendor/submodel"
    assert registry.resolve("nvidia", model, env)["runtime_model"] == f"nvidia/{model}"
    assert registry.compatible_config("nvidia", model, env)["providers"]["nvidia"]["models"][model]["modelID"] == model
    assert registry.resolve("nvidia", model, env)["configure_adapter"]


def test_missing_credentials_and_unknown_sources(registry):
    synthetic = "synthetic-model"
    assert registry.resolve("groq-free", synthetic, {})["reason"] == "missing-GROQ_API_KEY"
    with pytest.raises(ValueError):
        registry.compatible_config("groq-free", synthetic, {})
    assert not registry.resolve("cloudflare-workers-ai", synthetic, {"CLOUDFLARE_API_TOKEN": "secret"})["configured"]
    with pytest.raises(ValueError):
        registry.resolve("nonexistent-provider", synthetic, {})
    for bad_model in ("", "bad\nmodel", "/missing-model"):
        with pytest.raises(ValueError):
            registry.resolve("groq-free", bad_model, {})


def test_meta_ember_resolution_and_missing_credential(registry):
    env = {"META_API_KEY": "synthetic"}
    resolution = registry.resolve("meta", "muse-ember-1.1", env)
    assert resolution["configured"] is True
    assert resolution["runtime_model"] == "meta/muse-ember-1.1"
    config = registry.compatible_config("meta", "muse-ember-1.1", env)["providers"]["meta"]
    assert config["settings"]["baseURL"] == "https://api.meta.ai/v1"
    assert config["env"] == ["META_API_KEY"]
    assert config["models"]["muse-ember-1.1"]["modelID"] == "muse-ember-1.1"
    assert "synthetic" not in str(config)
    missing = registry.resolve("meta", "muse-ember-1.1", {})
    assert missing["configured"] is False
    assert missing["reason"] == "missing-META_API_KEY"
    assert registry.credential_status("meta", {})["configured"] is False


def test_registry_is_integration_metadata_not_model_allowlist(registry):
    assert registry.PROVIDERS
    for source, provider in registry.PROVIDERS.items():
        assert source
        assert provider.endpoint.startswith("https://")
        assert provider.credential.endswith("_KEY") or provider.credential.endswith("_TOKEN")
        assert not hasattr(provider, "explicit_models")


def test_workflow_consumes_registry():
    runner = Path("../.github/workflows/free-model-factory-run.yml").read_text()
    # Lane resolution checks credentials via the registry without a model ID.
    runner += Path(".github/scripts/free-model-factory-resolve-lane.sh").read_text()
    assert "factory_provider_registry.py credentials --source" in runner
    assert "factory_provider_registry.py config" in runner
    assert "base_url='https://" not in runner


def test_anonymous_providers_configure_without_credentials(registry):
    assert registry.credential_status("blockrun", {})["configured"] is True
    config = registry.compatible_config("blockrun", "example/model", {})["providers"]["blockrun"]
    assert config["settings"]["baseURL"] == "https://blockrun.ai/api/v1"
    assert config["env"] == ["BLOCKRUN_API_KEY"]


def test_endpoint_templates_resolve_from_additional_credentials(registry):
    env = {"DASHSCOPE_API_KEY": "synthetic", "ALIBABA_WORKSPACE_ID": "workspace-1"}
    config = registry.compatible_config("alibaba-model-studio", "example/model", env)["providers"]["alibaba-model-studio"]
    assert config["settings"]["baseURL"] == (
        "https://workspace-1.ap-southeast-1.maas.aliyuncs.com/compatible-mode/v1"
    )
    assert registry.missing_credentials(registry.PROVIDERS["alibaba-model-studio"], {"DASHSCOPE_API_KEY": "x"}) == [
        "ALIBABA_WORKSPACE_ID"
    ]


def test_provider_body_fields_reach_model_config(registry):
    config = registry.compatible_config("kado", "kado", {"KADO_API_KEY": "synthetic"})
    model = config["providers"]["kado"]["models"]["kado"]
    assert model["body"] == {"safety_identifier": "rotisserie-factory"}



def test_owner_held_provider_secrets_keep_exact_credential_names(registry):
    expected = {
        "deepseek": ("DEEPSEEK_API_KEY", "https://api.deepseek.com/v1"),
        "huggingface": ("HUGGING_FACE_API_KEY", "https://router.huggingface.co/v1"),
        "sambanova": ("SAMBA_NOVA_API_KEY", "https://api.sambanova.ai/v1"),
    }
    for source, (credential, endpoint) in expected.items():
        spec = registry.PROVIDERS[source]
        assert spec.credential == credential
        assert spec.endpoint == endpoint
        assert spec.anonymous is False
        assert registry.credential_status(source, {})["configured"] is False
        assert registry.resolve(source, "synthetic-model", {})["reason"] == f"missing-{credential}"
        env = {credential: "credential-secret"}
        assert registry.resolve(source, "synthetic-model", env)["configured"] is True
        config = registry.compatible_config(source, "synthetic-model", env)["providers"][source]
        assert config["settings"]["baseURL"] == endpoint
        assert config["env"] == [credential]
        assert "credential-secret" not in str(config)


def test_ai21_gateway_uses_secret_driven_headers(registry):
    env = {
        "AI21_API_KEY": "upstream-synthetic",
        "AI21_GATEWAY_KEY": "gateway-secret",
        "AI21_GATEWAY_USER_ID": "user-synthetic",
    }
    config = registry.compatible_config(
        "ai21", "gpt-6.2-astra", env
    )["providers"]["ai21"]
    assert config["name"] == "AI21 Gateway"
    assert config["settings"]["baseURL"] == "https://api.ai21.com/gateway/v1"
    assert config["package"] == "@opencode/ai/providers/openai/responses"
    assert config["env"] == ["AI21_API_KEY"]
    assert config["headers"] == {
        "x-ai21-key": "{env:AI21_GATEWAY_KEY}",
        "x-agent-id": "factory",
        "x-ai21-user-id": "{env:AI21_GATEWAY_USER_ID}",
        "x-upstream": "openai-codex",
    }
    assert "gateway-secret" not in str(config)
    assert "upstream-synthetic" not in str(config)
    assert registry.missing_credentials(
        registry.PROVIDERS["ai21"], {"AI21_API_KEY": "upstream-synthetic"}
    ) == ["AI21_GATEWAY_KEY", "AI21_GATEWAY_USER_ID"]
    assert registry.resolved_headers(registry.PROVIDERS["ai21"], env) == {
        "x-ai21-key": "gateway-secret",
        "x-agent-id": "factory",
        "x-ai21-user-id": "user-synthetic",
        "x-upstream": "openai-codex",
    }


def test_isolated_registry_module_restores_sys_modules_on_exit():
    """Leaving the isolated registry module must not leave a replacement in
    ``sys.modules`` for sibling xdist modules on the same worker (regression
    guard for the #639/#645 import-order flake)."""
    name = "factory_provider_registry_under_test"
    before = sys.modules.get(name)
    with _isolated_registry_module() as module:
        assert module is not None
        assert module.__name__ == name
        assert sys.modules.get(name) is module
    assert sys.modules.get(name) is before
