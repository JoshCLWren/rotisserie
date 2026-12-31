"""Provider discovery is driven by live catalogs and integration metadata."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

SCRIPT = Path(__file__).resolve().parents[1] / ".github/scripts/factory_provider_candidates.py"
sys.path.insert(0, str(SCRIPT.parent))


def load_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("factory_provider_candidates", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


CANDIDATES = load_module()


def test_all_compatible_registry_providers_have_catalog_adapters() -> None:
    from factory_provider_registry import PROVIDERS

    for source in PROVIDERS:
        model = "example/new-upstream-model"
        row: dict[str, object] = {"id": model}
        if source in ("openrouter-free", "tokenharbor-free", "experiential-free", "routeway-free", "anyapi", "bazaarlink"):
            model = f"{model}:free"
            row["id"] = model
        elif source == "runcrate-free":
            row["free_tier"] = True
        elif source == "requesty-free":
            row["pricing"] = {"prompt": "0", "completion": "0"}
        elif source == "cheapllm-free":
            model = "deepseek-v4.1-flash-1017"
            row["id"] = model
        elif source == "gemini-free":
            model = "models/gemini-helium"
            row["id"] = model
        elif source == "meta":
            model = "muse-ember-1.1"
            row["id"] = model
        elif source == "blockrun":
            row["billing_mode"] = "free"
        elif source == "kilo-gateway":
            row["isFree"] = True
        elif source == "mixlayer":
            model = f"{model}-free"
            row["id"] = model
        catalog = json.dumps({"data": [row]})
        result = CANDIDATES.discover(source, catalog)
        assert result.status == "available", source
        assert [candidate.model for candidate in result.candidates] == [model]


def test_openrouter_free_adapter_requires_published_free_endpoint() -> None:
    catalog = json.dumps({"data": [
        {"id": "example/paid", "pricing": {"prompt": "4", "completion": "1"}},
        {"id": "example/unpriced"},
        {"id": "example/no-tools:free", "supported_parameters": []},
        {"id": "example/image:free", "type": "image"},
        {"id": "example/free:free", "pricing": {"prompt": "0", "completion": "0"}},
    ]})
    result = CANDIDATES.discover("openrouter-free", catalog)
    assert [item.model for item in result.candidates] == ["example/free:free"]
    assert result.candidates[0].runtime_model == "openrouter/example/free:free"
    # Other providers are not affected by the OpenRouter free endpoint policy.
    generic = CANDIDATES.discover("orcarouter", catalog)
    assert {item.model for item in generic.candidates} == {
        "example/free:free", "example/paid", "example/unpriced",
    }


def test_runcrate_free_adapter_requires_published_free_tier() -> None:
    catalog = json.dumps({"data": [
        {"id": "vendor/paid"},
        {"id": "vendor/free", "free_tier": True},
    ]})
    result = CANDIDATES.discover("runcrate-free", catalog)
    assert [item.model for item in result.candidates] == ["vendor/free"]


def test_experiential_free_adapter_requires_free_lane() -> None:
    catalog = json.dumps({"data": [
        {"id": "vendor/paid"},
        {"id": "vendor/free:free"},
    ]})
    result = CANDIDATES.discover("experiential-free", catalog)
    assert [item.model for item in result.candidates] == ["vendor/free:free"]


def test_experiential_free_gpt_6_luna_uses_the_published_free_lane() -> None:
    # Experiential publishes a priced gpt-6-luna beside the zero-price
    # gpt-6-luna:free route; only the :free lane is a candidate.
    catalog = json.dumps({"data": [
        {"id": "gpt-6-luna"},
        {"id": "gpt-6-luna:free"},
    ]})
    result = CANDIDATES.discover("experiential-free", catalog)
    assert [item.model for item in result.candidates] == ["gpt-6-luna:free"]
    assert result.candidates[0].runtime_model == "experiential/gpt-6-luna:free"


def test_gemini_free_admits_helium_and_rejects_paid_only_models() -> None:
    # Google lists every model in one catalog with no free flag. Helium is
    # published free of charge on the free tier; Argon (deprecated, routes
    # to Carbon), Carbon and Neon are not available on the free tier.
    catalog = json.dumps({"data": [
        {"id": "models/gemini-helium"},
        {"id": "models/gemini-4-argon"},
        {"id": "models/gemini-4-carbon"},
        {"id": "gemini-4-neon"},
    ]})
    result = CANDIDATES.discover("gemini-free", catalog)
    assert [item.model for item in result.candidates] == ["models/gemini-helium"]


def test_gemini_free_rejects_unrecognized_models_without_affirmative_evidence() -> None:
    catalog = json.dumps({"data": [
        {"id": "models/gemini-9-uranium", "pricing": {"prompt": "5", "completion": "15"}},
        {"id": "models/gemini-9-uranium-lite", "pricing": {"prompt": "0", "completion": "0"}},
    ]})
    result = CANDIDATES.discover("gemini-free", catalog)
    assert result.candidates == ()


def test_openrouter_free_admits_intellect_4_free_route() -> None:
    catalog = json.dumps({"data": [
        {"id": "prime-intellect/intellect-4"},
        {"id": "prime-intellect/intellect-4:free"},
    ]})
    result = CANDIDATES.discover("openrouter-free", catalog)
    assert [item.model for item in result.candidates] == [
        "prime-intellect/intellect-4:free",
    ]


def test_routeway_free_adapter_requires_free_ids() -> None:
    catalog = json.dumps({"data": [
        {"id": "paid-model"},
        {"id": "gemma-4-26b-a4b-it-chimerax:free"},
    ]})
    result = CANDIDATES.discover("routeway-free", catalog)
    assert [item.model for item in result.candidates] == ["gemma-4-26b-a4b-it-chimerax:free"]


def test_requesty_free_adapter_uses_zero_price_models() -> None:
    catalog = json.dumps({"data": [
        {"id": "vendor/paid", "pricing": {"prompt": "1", "completion": "2"}},
        {"id": "vendor/free", "pricing": {"prompt": "0", "completion": "0"}},
        {"id": "nvidia/nemotron-3-ultra-550b-a55b"},
    ]})
    result = CANDIDATES.discover("requesty-free", catalog)
    assert {item.model for item in result.candidates} == {
        "vendor/free", "nvidia/nemotron-3-ultra-550b-a55b",
    }


def test_cheapllm_free_adapter_requires_free_model() -> None:
    catalog = json.dumps({"data": [
        {"id": "paid-model"},
        {"id": "deepseek-v4.1-flash-1017"},
    ]})
    result = CANDIDATES.discover("cheapllm-free", catalog)
    assert [item.model for item in result.candidates] == ["deepseek-v4.1-flash-1017"]


def test_meta_adapter_admits_only_the_pinned_ember_model() -> None:
    catalog = json.dumps({"data": [
        {"id": "muse-spark-1.1"},
        {"id": "muse-ember-1.1"},
        {"id": "llama-4-maverick"},
    ]})
    result = CANDIDATES.discover("meta", catalog)
    assert [item.model for item in result.candidates] == ["muse-ember-1.1"]
    assert result.candidates[0].runtime_model == "meta/muse-ember-1.1"


def test_tokenharbor_free_adapter_uses_published_free_metadata() -> None:
    catalog = json.dumps({"data": [
        {"id": "vendor/paid"},
        {"id": "vendor/suffix:free"},
        {"id": "vendor/tiered", "tier": "free"},
        {"id": "vendor/flagged", "free": True},
        {"id": "vendor/zero", "pricing": {"prompt": "0", "completion": "0.0"}},
    ]})
    result = CANDIDATES.discover("tokenharbor-free", catalog)
    assert {item.model for item in result.candidates} == {
        "vendor/suffix:free", "vendor/tiered", "vendor/flagged", "vendor/zero",
    }


def test_opencode_uses_live_selector_as_published() -> None:
    result = CANDIDATES.discover(
        "opencode-free",
        "opencode/code-1\nopencode/paid-2\nother/model\n",
    )
    assert result.status == "available"
    assert [item.model for item in result.candidates] == ["code-1", "paid-2"]


def test_omniroute_requires_provider_published_routes() -> None:
    assert CANDIDATES.discover("omniroute-free", json.dumps({"data": []})).candidates == ()
    result = CANDIDATES.discover(
        "omniroute-free",
        json.dumps({"data": [{"id": "example/dynamic-route"}]}),
    )
    assert [item.runtime_model for item in result.candidates] == [
        "omniroute/example/dynamic-route",
    ]


def test_invalid_catalog_fails_without_inventing_models() -> None:
    result = CANDIDATES.discover("openrouter-free", "not json")
    assert result.status == "invalid"
    assert result.candidates == ()


def test_kilo_without_catalog_is_runtime_only() -> None:
    result = CANDIDATES.discover("kilo-auto", "ignored")
    assert result.mode == "runtime_only"
    assert result.status == "indeterminate"
    assert result.candidates == ()


def test_unknown_provider_fails() -> None:
    try:
        CANDIDATES.discover("nonexistent", "{}")
    except ValueError as exc:
        assert "unsupported factory provider" in str(exc)
    else:
        raise AssertionError("unknown provider was silently allowed")


def test_catalog_without_type_metadata_skips_non_chat_models() -> None:
    """NVIDIA lists embedding/rerank/safety NIMs that cannot run a coding session."""
    catalog = json.dumps({"data": [{"id": model} for model in (
        "nvidia/embed-qa-4",
        "nvidia/llama-3.2-nemoretriever-1b-vlm-embed-v1",
        "nvidia/nv-rerankqa-mistral-4b-v3",
        "nvidia/llama-3.1-nemoguard-8b-content-safety",
        "nvidia/llama-3.1-nemotron-70b-reward",
        "nvidia/nemotron-parse",
        "qwen/qwen3-coder-480b-a35b-instruct",
        "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning",
    )]})
    discovery = CANDIDATES.discover("nvidia", catalog)
    models = {candidate.model for candidate in discovery.candidates}
    assert models == {"qwen/qwen3-coder-480b-a35b-instruct",
                      "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning"}



def test_catalog_without_type_metadata_excludes_observed_specialist_models() -> None:
    """Specialist IDs observed in live repair leases cannot run a coding session."""
    catalog = json.dumps({"data": [{"id": model} for model in (
        "Whisper-Large-v3",
        "E5-Mistral-7B-Instruct",
        "bge-m3",
        "image-01",
        "stable-diffusion-xl-base-v10",
        "FLUX.2-pro",
        "plamo-3.0-translate-trial",
        "Olala-v1.0-translate",
        "qwen/qwen3-vl-30b-a3b",
        "nvidia/nemotron-3.5-super-vl",
        "deepseek-ai/DeepSeek-V4-Pro",
    )]})
    result = CANDIDATES.discover("infercom", catalog)
    assert {c.model for c in result.candidates} == {
        "qwen/qwen3-vl-30b-a3b",
        "nvidia/nemotron-3.5-super-vl",
        "deepseek-ai/DeepSeek-V4-Pro",
    }


def test_explicit_language_metadata_is_trusted_over_the_name_heuristic() -> None:
    catalog = json.dumps({"data": [{"id": "vendor/guard-coder-7b", "type": "language"}]})
    assert [c.model for c in CANDIDATES.discover("nvidia", catalog).candidates] == ["vendor/guard-coder-7b"]


def test_blockrun_free_adapter_requires_published_free_billing() -> None:
    catalog = json.dumps({"data": [
        {"id": "paid/model", "billing_mode": "paid", "pricing": {"input": 8, "output": 40}},
        {"id": "free/model", "billing_mode": "free", "pricing": {"input": 0, "output": 0}},
        {"id": "zero/model", "pricing": {"input": 0, "output": "0.00"}},
    ]})
    result = CANDIDATES.discover("blockrun", catalog)
    assert {item.model for item in result.candidates} == {"free/model", "zero/model"}


def test_kilo_gateway_free_adapter_requires_affirmative_is_free() -> None:
    catalog = json.dumps({"data": [
        {"id": "paid/model", "isFree": False, "pricing": {"prompt": "1", "completion": "2"}},
        {"id": "free/model", "isFree": True, "pricing": {"prompt": "0", "completion": "0"}},
        # Flipped record: zero prices linger but isFree is no longer
        # affirmative free evidence, so it must not be admitted.
        {"id": "flipped/model", "isFree": False, "pricing": {"prompt": "0", "completion": "0"}},
    ]})
    result = CANDIDATES.discover("kilo-gateway", catalog)
    assert {item.model for item in result.candidates} == {"free/model"}


def test_kilo_gateway_solar_mini_free_route() -> None:
    # Kilo published Solar Mini 4.5 free through 2026-12-21; the isFree
    # flag is the availability window. The same free-route id, after Kilo
    # flips it to paid, stays excluded even when prices remain zero.
    catalog = json.dumps({"data": [
        {"id": "upstage/solar-mini-4-5-free", "isFree": False,
         "pricing": {"prompt": "0", "completion": "0"}},
        {"id": "prime-intellect/intellect-4:free", "isFree": True},
    ]})
    result = CANDIDATES.discover("kilo-gateway", catalog)
    assert {item.model for item in result.candidates} == {
        "prime-intellect/intellect-4:free",
    }


def test_anyapi_free_adapter_requires_published_free_routes() -> None:
    catalog = json.dumps({"data": [
        {"id": "paid/model", "pricing": {"prompt": "1", "completion": "2"}},
        {"id": "vendor/free:free", "pricing": {"prompt": "0", "completion": "0"}},
        {"id": "vendor/zero", "pricing": {"prompt": "0", "completion": "0"}},
    ]})
    result = CANDIDATES.discover("anyapi", catalog)
    assert {item.model for item in result.candidates} == {"vendor/free:free", "vendor/zero"}


def test_ai21_gateway_accepts_anthropic_model_type_catalog() -> None:
    catalog = json.dumps({"data": [
        {"id": "claude-haiku-4-5-20251001", "type": "model"},
        {"id": "gpt-4o-mini", "type": "model"},
    ]})
    result = CANDIDATES.discover("ai21", catalog)
    assert {item.model for item in result.candidates} == {
        "claude-haiku-4-5-20251001", "gpt-4o-mini",
    }


def test_ai21_gateway_accepts_codex_model_catalog_shape() -> None:
    catalog = json.dumps({"models": [
        {"slug": "gpt-6.2-astra", "visibility": "list", "supported_in_api": True},
        {"slug": "gpt-reserve", "visibility": "hide", "supported_in_api": True},
        {"slug": "disabled-model", "visibility": "list", "supported_in_api": False},
    ]})
    result = CANDIDATES.discover("ai21", catalog)
    assert {item.model for item in result.candidates} == {"gpt-6.2-astra"}


def test_bazaarlink_free_adapter_requires_published_free_routes() -> None:
    catalog = json.dumps({"data": [
        {"id": "paid/model", "pricing": {"prompt": "1", "completion": "2"}},
        {"id": "vendor/free:free", "pricing": {"prompt": "0", "completion": "0"}},
        {"id": "vendor/zero", "pricing": {"prompt": "0", "completion": "0"}},
    ]})
    result = CANDIDATES.discover("bazaarlink", catalog)
    assert {item.model for item in result.candidates} == {"vendor/free:free", "vendor/zero"}


def test_owner_held_providers_discover_published_models_without_price_filter() -> None:
    catalog = json.dumps({"data": [
        {"id": "vendor/priced-model", "pricing": {"prompt": "9", "completion": "9"}},
    ]})
    for source in ("deepseek", "huggingface", "sambanova"):
        result = CANDIDATES.discover(source, catalog)
        assert result.status == "available", source
        assert [item.model for item in result.candidates] == ["vendor/priced-model"]
