#!/usr/bin/env python3
"""One authoritative mapping from factory quota sources to OpenCode providers.

Factory source keys remain stable for budgets and the factory store. The provider/model
selector and compatible API configuration are derived from this registry.
Published upstream model IDs are passed through without prefix rewriting.
"""
from __future__ import annotations

import argparse
import json
import os
import re
from dataclasses import dataclass
from collections.abc import Iterable, Mapping


@dataclass(frozen=True)
class ProviderSpec:
    provider: str
    credential: str
    endpoint: str
    name: str
    additional_credentials: tuple[str, ...] = ()
    headers: tuple[tuple[str, str], ...] = ()
    # Declarative delivery marker: proven semantic-review delivery. Flipping
    # this only reorders targeted review dispatch; independence stays
    # authoritative in candidate selection.
    review_preferred: bool = False
    # Keyless integrations (BlockRun, OVHcloud, AI Horde, VLM Run, Kilo
    # gateway) accept unauthenticated calls; their credential is optional.
    anonymous: bool = False
    # Provider-required request body fields (e.g. Kado safety_identifier).
    body: tuple[tuple[str, str], ...] = ()
    # OpenCode provider package; defaults to OpenAI Chat Completions. The AI21
    # Gateway Codex upstream speaks Responses API instead.
    package: str = "@opencode/ai/providers/openai-compatible"



# The Meta lane is pinned by owner rule: it runs only this model, and neither
# direction of fleet failover may cross its boundary. A Meta-assigned worker
# fails closed (no_capacity / provider unavailable) instead of rerouting to
# another provider, and Meta is never a failover target for other providers'
# work unless that work was explicitly pinned to Meta (its assigned source is
# Meta). See restrict_failover_sources.
META_SOURCE = "meta"
META_MODEL = "muse-ember-1.1"


def restrict_failover_sources(assigned_source: str, eligible: Iterable[str]) -> set[str]:
    """Failover candidates for one assigned source, honoring the Meta pin.

    Assigned Meta -> Meta only. Any other assigned source -> eligible minus
    Meta. Callers pass the worker's assigned source (or the explicitly pinned
    provider, which the workflow validates equals the assigned source), so an
    explicitly pinned Meta request arrives here as assigned Meta.
    """
    allowed = {str(source) for source in eligible}
    if assigned_source == META_SOURCE:
        return allowed & {META_SOURCE}
    return allowed - {META_SOURCE}


# Provider IDs, credential names, and endpoints belong here, not in workflows.
# Retired 2026-11-17 (owner rule: drop a provider only when ALL its models are
# paid-only): requesty refused every model (555x "balance is too low").
# This is declarative integration metadata, not a model-name guesser.
PROVIDERS: Mapping[str, ProviderSpec] = {
    "nvidia": ProviderSpec("nvidia", "NVIDIA_API_KEY", "https://integrate.api.nvidia.com/v1", "NVIDIA published API models"),
    "z-ai": ProviderSpec("z-ai", "Z_AI_API_KEY", "https://api.z.ai/api/paas/v4", "Z.AI free capacity"),
    "ollama-cloud": ProviderSpec("ollama-cloud", "OLLAMA_API_KEY", "https://ollama.com/v1", "Ollama Cloud free capacity"),
    "vercel-ai-gateway": ProviderSpec("vercel", "AI_GATEWAY_API_KEY", "https://ai-gateway.vercel.sh/v1", "Vercel AI Gateway free capacity"),
    "mistral": ProviderSpec("mistral", "MISTRAL_API_KEY", "https://api.mistral.ai/v1", "Mistral Codestral"),
    "orcarouter": ProviderSpec("orcarouter", "ORCAROUTER_API_KEY", "https://api.orcarouter.ai/v1", "OrcaRouter free capacity"),
    "pollinations": ProviderSpec("pollinations", "POLLINATIONS_API_KEY", "https://gen.pollinations.ai/v1", "Pollinations AI"),
    "gemini-free": ProviderSpec("google", "GEMINI_API_KEY", "https://generativelanguage.googleapis.com/v1beta/openai", "Google Gemini API Free", headers=(("x-goog-api-client", "rotisserie-factory-oai/1.0"),)),
    "groq-free": ProviderSpec("groq", "GROQ_API_KEY", "https://api.groq.com/openai/v1", "GroqCloud Free"),
    "aion-free": ProviderSpec("aion", "AION_API_KEY", "https://api.aionlabs.ai/v1", "Aion Labs Daily Free Credit"),
    "cohere-eval": ProviderSpec("cohere", "COHERE_API_KEY", "https://api.cohere.ai/compatibility/v1", "Cohere Evaluation Key"),
    "typhoon-free": ProviderSpec("typhoon", "TYPHOON_API_KEY", "https://api.opentyphoon.ai/v1", "Typhoon Free API"),
    "cloudflare-workers-ai": ProviderSpec("cloudflare-workers-ai", "CLOUDFLARE_API_TOKEN", "https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/v1", "Cloudflare Workers AI Free", additional_credentials=("CLOUDFLARE_ACCOUNT_ID",)),
    "experiential-free": ProviderSpec("experiential", "EXPERIENTIAL_LABS_API_KEY", "https://api.experientiallabs.ai/v1", "Experiential Labs Free"),
    "runcrate-free": ProviderSpec("runcrate", "RUNCRATE_API_KEY", "https://api.runcrate.ai/v1", "Runcrate Free"),
    "tokenharbor-free": ProviderSpec("tokenharbor", "TOKEN_HARBOR_API_KEY", "https://tokenharbor.ai/v1", "Token Harbor Free"),
    "routeway-free": ProviderSpec("routeway", "ROUTEWAY_API_KEY", "https://api.routeway.ai/v1", "Routeway Free"),
    "requesty-free": ProviderSpec("requesty", "REQUESTY_API_KEY", "https://router.requesty.ai/v1", "Requesty Free"),
    "cheapllm-free": ProviderSpec("cheapllm", "CHEAPLLM_API_KEY", "https://cheapllm.shop/v1", "CheapLLM Free", headers=(("User-Agent", "rotisserie-factory/1.0"),)),
    "meta": ProviderSpec("meta", "META_API_KEY", "https://api.meta.ai/v1", "Meta (Muse Ember)"),
    "ai-horde": ProviderSpec("ai-horde", "AI_HORDE_API_KEY", "https://oai.aihorde.net/v1", "AI Horde", anonymous=True),
    "aihubmix": ProviderSpec("aihubmix", "AIHUBMIX_API_KEY", "https://aihubmix.com/v1", "AIHubMix (free models)"),
    "alibaba-model-studio": ProviderSpec("alibaba-model-studio", "DASHSCOPE_API_KEY", "https://{WorkspaceId}.ap-southeast-1.maas.aliyuncs.com/compatible-mode/v1", "Alibaba Cloud Model Studio (Qwen)", additional_credentials=("ALIBABA_WORKSPACE_ID",)),
    "amd-radeon-cloud": ProviderSpec("amd-radeon-cloud", "AMD_RADEON_API_KEY", "https://developer.amd.com.cn/radeon/api/v1", "AMD Radeon Cloud (Token Factory)"),
    "anyapi": ProviderSpec("anyapi", "ANYAPI_API_KEY", "https://api.anyapi.ai/v1", "AnyAPI"),
    "axforge": ProviderSpec("axforge", "AXFORGE_API_KEY", "https://api.axforge.ai/v1", "AxForge"),
    "bazaarlink": ProviderSpec("bazaarlink", "BAZAARLINK_API_KEY", "https://api.bazaarlink.ai/v1", "BazaarLink"),
    "beatapi": ProviderSpec("beatapi", "BEATAPI_API_KEY", "https://api.beatapi.io/v1", "BeatAPI"),
    "berget-ai": ProviderSpec("berget-ai", "BERGET_API_KEY", "https://api.berget.ai", "Berget AI"),
    "bf16": ProviderSpec("bf16", "BF16_API_KEY", "https://api.bf16.ai/v1", "BF16"),
    "blockrun": ProviderSpec("blockrun", "BLOCKRUN_API_KEY", "https://blockrun.ai/api/v1", "BlockRun", anonymous=True),
    "bytez": ProviderSpec("bytez", "BYTEZ_API_KEY", "https://api.bytez.com/models/v2/openai/v1", "Bytez"),
    "cerebras": ProviderSpec("cerebras", "CEREBRAS_API_KEY", "https://api.cerebras.ai/v1", "Cerebras Inference"),
    "dahl-inference": ProviderSpec("dahl-inference", "DAHL_API_KEY", "https://inference.dahl.global/v1", "Dahl Inference"),
    "howtofix": ProviderSpec("howtofix", "HOWTOFIX_API_KEY", "https://api.howtofix.si/v1", "HowToFix"),
    "fireworks-ai": ProviderSpec("fireworks-ai", "FIREWORKS_AI_API_KEY", "https://api.fireworks.ai/inference/v1", "Fireworks AI"),
    "freeinference": ProviderSpec("freeinference", "FREEINFERENCE_API_KEY", "https://freeinference.org/v1", "FreeInference"),
    "gonka-broker": ProviderSpec("gonka-broker", "GONKA_BROKER_API_KEY", "https://proxy.gonkabroker.com/v1", "Gonka Broker"),
    "iflytek-spark-lite": ProviderSpec("iflytek-spark-lite", "IFLYTEK_API_KEY", "https://spark-api-open.xf-yun.com/v1", "iFlytek Spark Lite"),
    "inception-labs": ProviderSpec("inception-labs", "INCEPTION_API_KEY", "https://api.inceptionlabs.ai/v1", "Inception Labs"),
    "inferbase": ProviderSpec("inferbase", "INFERBASE_API_KEY", "https://api.inferbase.ai/v1", "Inferbase"),
    "infercom": ProviderSpec("infercom", "INFERCOM_API_KEY", "https://api.infercom.ai/v1", "Infercom (SambaNova EU)"),
    "kado": ProviderSpec("kado", "KADO_API_KEY", "https://api.kado.so/v1", "Kado", body=(("safety_identifier", "rotisserie-factory"),)),
    "kilo-gateway": ProviderSpec("kilo-gateway", "KILO_GATEWAY_API_KEY", "https://ai-gateway.kilo.ai/api/v1", "Kilo AI Gateway", anonymous=True),
    "kiosapi-id": ProviderSpec("kiosapi-id", "KIOSAPI_API_KEY", "https://api.kiosapi.id/v1", "Kiosapi.id"),
    "krafton-raon": ProviderSpec("krafton-raon", "KRAFTON_API_KEY", "https://raon-api.krafton.ai/v1", "KRAFTON Raon"),
    "liquid-ai": ProviderSpec("liquid-ai", "LIQUID_API_KEY", "https://api.liquid.ai/openai/v1", "Liquid AI Console API"),
    "llm-kiwi": ProviderSpec("llm-kiwi", "LLM_KIWI_API_KEY", "https://api.llm.kiwi/v1", "LLM.kiwi"),
    "merkium": ProviderSpec("merkium", "MERKIUM_API_KEY", "https://chat.merkium.nl/api/v1", "Merkium"),
    "mixlayer": ProviderSpec("mixlayer", "MIXLAYER_API_KEY", "https://mixlayer.ai/v1", "Mixlayer"),
    "moark": ProviderSpec("moark", "MOARK_API_KEY", "https://api.moark.com/v1", "Moark (Gitee AI)"),
    "modelscope": ProviderSpec("modelscope", "MODELSCOPE_API_KEY", "https://api-inference.modelscope.cn/v1/", "ModelScope API-Inference"),
    "munito": ProviderSpec("munito", "MUNITO_API_KEY", "https://api.munito.ai/inference/v1", "Munito AI"),
    "nous-portal": ProviderSpec("nous-portal", "NOUS_API_KEY", "https://inference-api.nousresearch.com/v1", "Nous Portal"),
    "novai": ProviderSpec("novai", "NOVAI_API_KEY", "https://aiapi-pro.com/v1", "NovAI"),
    "novita": ProviderSpec("novita", "NOVITA_API_KEY", "https://api.novita.ai/openai", "Novita AI"),
    "nscale": ProviderSpec("nscale", "NSCALE_API_KEY", "https://inference.api.nscale.com/v1", "Nscale"),
    "openai": ProviderSpec("openai", "OPENAI_API_KEY", "https://api.openai.com/v1", "OpenAI API data-sharing program"),
    "ovh": ProviderSpec("ovh", "OVH_API_KEY", "https://oai.endpoints.kepler.ai.cloud.ovh.net/v1", "OVHcloud AI Endpoints", anonymous=True),
    "plamo-api": ProviderSpec("plamo-api", "PLAMO_API_KEY", "https://api.platform.preferredai.jp/v1", "PLaMo API (Preferred Networks)"),
    "plugsky": ProviderSpec("plugsky", "PLUGSKY_API_KEY", "https://api.plugsky.com/v1", "Plugsky"),
    "public-ai": ProviderSpec("public-ai", "PUBLICAI_API_KEY", "https://api.publicai.co/v1", "Public AI Inference Utility"),
    "regolo-ai": ProviderSpec("regolo-ai", "REGOLO_API_KEY", "https://api.regolo.ai/v1", "Regolo.ai"),
    "sakura-ai-engine": ProviderSpec("sakura-ai-engine", "SAKURA_API_KEY", "https://api.ai.sakura.ad.jp", "Sakura AI Engine"),
    "sea-lion-api": ProviderSpec("sea-lion-api", "SEA_LION_API_KEY", "https://api.sea-lion.ai/v1", "SEA-LION API"),
    "siliconflow": ProviderSpec("siliconflow", "SILICONFLOW_API_KEY", "https://api.siliconflow.com/v1", "SiliconFlow"),
    "siliconflow-cn": ProviderSpec("siliconflow-cn", "SILICONFLOW_CN_API_KEY", "https://api.siliconflow.cn/v1", "SiliconFlow (China)"),
    "synap": ProviderSpec("synap", "SYNAP_API_KEY", "https://synap402.com/v1", "Synap"),
    "tencent-cloud-tokenhub": ProviderSpec("tencent-cloud-tokenhub", "TENCENT_TOKENHUB_API_KEY", "https://tokenhub-intl.tencentcloudmaas.com/v1", "Tencent Cloud TokenHub"),
    "tinker": ProviderSpec("tinker", "TINKER_API_KEY", "https://tinker.thinkingmachines.dev/services/tinker-prod/oai/api/v1", "Tinker (Thinking Machines Lab)"),
    "together": ProviderSpec("together", "TOGETHER_API_KEY", "https://api.together.ai/v1", "Together AI"),
    "vlm-run-gateway": ProviderSpec("vlm-run-gateway", "VLM_RUN_API_KEY", "https://gateway.vlm.run/v1/openai", "VLM Run Gateway", anonymous=True),
    "zhipu-bigmodel": ProviderSpec("zhipu-bigmodel", "ZHIPU_API_KEY", "https://open.bigmodel.cn/api/paas/v4", "Zhipu BigModel (China)"),
    "zro": ProviderSpec("zro", "ZRO_API_KEY", "https://zro.moonmath.ai/v1", "Zro (MoonMath)"),
    # The retired AI21 Studio API returned HTTP 410. The Gateway proxies the
    # caller's own upstream credential (Authorization: Bearer via `env`), while
    # gateway identity travels in secret-driven headers that OpenCode resolves
    # from its environment. The Codex upstream speaks Responses API and uses
    # the ChatGPT sign-in token instead of an OpenAI API key.
    "ai21": ProviderSpec(
        "ai21",
        "AI21_API_KEY",
        "https://api.ai21.com/gateway/v1",
        "AI21 Gateway",
        additional_credentials=("AI21_GATEWAY_KEY", "AI21_GATEWAY_USER_ID"),
        headers=(
            ("x-ai21-key", "{env:AI21_GATEWAY_KEY}"),
            ("x-agent-id", "factory"),
            ("x-ai21-user-id", "{env:AI21_GATEWAY_USER_ID}"),
            ("x-upstream", "openai-codex"),
        ),
        package="@opencode/ai/providers/openai/responses",
    ),
    "baidu-qianfan": ProviderSpec("baidu-qianfan", "BAIDU_QIANFAN_API_KEY", "https://qianfan.baidubce.com/v2", "Baidu Qianfan"),
    "hpc-ai-model-apis": ProviderSpec("hpc-ai-model-apis", "HPC_AI_API_KEY", "https://api.hpc-ai.com/v1", "HPC-AI Model APIs"),
    "llmtr": ProviderSpec("llmtr", "LLMTR_API_KEY", "https://llmtr.com/v1", "LLMTR"),
    "meganova-ai": ProviderSpec("meganova-ai", "MEGANOVA_API_KEY", "https://api.meganova.ai/v1", "MegaNova AI"),
    "sarvam": ProviderSpec("sarvam", "SARVAM_API_KEY", "https://api.sarvam.ai/v1", "Sarvam AI"),
    "volcengine-ark": ProviderSpec("volcengine-ark", "VOLCENGINE_ARK_API_KEY", "https://ark.cn-beijing.volces.com/api/v3", "Volcengine Ark (ByteDance Doubao)"),
    "wallaby": ProviderSpec("wallaby", "WALLABY_API_KEY", "https://api.wallabytoken.com/v1", "Wallaby"),
    "deepseek": ProviderSpec("deepseek", "DEEPSEEK_API_KEY", "https://api.deepseek.com/v1", "DeepSeek API"),
    "huggingface": ProviderSpec("huggingface", "HUGGING_FACE_API_KEY", "https://router.huggingface.co/v1", "Hugging Face Inference Providers"),
    "sambanova": ProviderSpec("sambanova", "SAMBA_NOVA_API_KEY", "https://api.sambanova.ai/v1", "SambaNova Cloud"),
}

MODEL_ID_RE = re.compile(r"^[^\s\x00-\x1f]+$")
ENV_PLACEHOLDER_RE = re.compile(r"\{env:([A-Za-z_][A-Za-z0-9_]*)\}")
ENDPOINT_SUBSTITUTIONS = (
    ("{account_id}", "CLOUDFLARE_ACCOUNT_ID"),
    ("{WorkspaceId}", "ALIBABA_WORKSPACE_ID"),
)


def resolved_endpoint(spec: ProviderSpec, env: Mapping[str, str]) -> str:
    """Resolve endpoint templates from configured integration credentials."""
    endpoint = spec.endpoint
    for placeholder, key in ENDPOINT_SUBSTITUTIONS:
        if placeholder in endpoint:
            endpoint = endpoint.replace(placeholder, env.get(key, ""))
    return endpoint


def resolved_headers(spec: ProviderSpec, env: Mapping[str, str]) -> dict[str, str]:
    """Expand secret-backed {env:NAME} headers for direct provider HTTP calls.

    OpenCode resolves the same placeholders in its own generated config, so
    committed metadata never contains a secret value.
    """
    return {
        name: ENV_PLACEHOLDER_RE.sub(lambda match: env.get(match.group(1), ""), value)
        for name, value in spec.headers
    }


def get_spec(source: str, model: str) -> ProviderSpec:
    if source not in PROVIDERS:
        raise ValueError(f"unknown factory source: {source}")
    if not model or not MODEL_ID_RE.fullmatch(model) or model.startswith("/"):
        raise ValueError("invalid upstream model ID")
    return PROVIDERS[source]


def missing_credentials(spec: ProviderSpec, env: Mapping[str, str]) -> list[str]:
    if spec.anonymous:
        return []
    return [key for key in (spec.credential, *spec.additional_credentials) if not env.get(key)]


def resolve(source: str, model: str, env: Mapping[str, str]) -> dict[str, object]:
    spec = get_spec(source, model)
    missing = missing_credentials(spec, env)
    return {
        "runtime_model": f"{spec.provider}/{model}",
        "branch_suffix": source,
        "configured": not missing,
        "reason": "configured" if not missing else f"missing-{missing[0]}",
        "configure_adapter": True,
    }


def compatible_config(source: str, model: str, env: Mapping[str, str]) -> dict[str, object]:
    spec = get_spec(source, model)
    missing = missing_credentials(spec, env)
    if missing:
        raise ValueError(f"missing provider configuration: {missing[0]}")
    endpoint = resolved_endpoint(spec, env)
    model_config: dict[str, object] = {"name": model, "modelID": model}
    if spec.body:
        model_config["body"] = dict(spec.body)
    return {"providers": {spec.provider: {
        "name": spec.name,
        "package": spec.package,
        "env": [spec.credential],
        "settings": {"baseURL": endpoint},
        "headers": dict(spec.headers),
        "models": {model: model_config},
    }}}


def credential_status(source: str, env: Mapping[str, str]) -> dict[str, object]:
    """Expose capability without requiring a checked-in model ID."""
    spec = PROVIDERS.get(source)
    if spec is None:
        raise ValueError(f"unknown factory source: {source}")
    missing = missing_credentials(spec, env)
    return {
        "configured": not missing,
        "reason": "configured" if not missing else f"missing-{missing[0]}",
        "branch_suffix": source,
        "configure_adapter": True,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("resolve", "config", "credentials"))
    parser.add_argument("--source", required=True)
    parser.add_argument("--model")
    args = parser.parse_args()
    try:
        if args.command == "credentials":
            result = credential_status(args.source, os.environ)
        else:
            if not args.model:
                parser.error("this command requires --model")
            result = (
                resolve(args.source, args.model, os.environ)
                if args.command == "resolve"
                else compatible_config(args.source, args.model, os.environ)
            )
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(result, separators=(",", ":"), sort_keys=True))
    return 0


if __name__ == "__main__":
    with __import__("contextlib").suppress(ImportError):
        __import__("factory_crash").install()
    raise SystemExit(main())
