#!/usr/bin/env python3
"""Normalize provider-specific model discovery into factory candidates.

The adapters in this module only interpret provider catalogs. Fetching a live
catalog remains the caller's responsibility so credentials, retry policy, and
provider-specific transport stay at the execution boundary.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Protocol

from factory_provider_registry import META_MODEL, PROVIDERS



@dataclass(frozen=True)
class Candidate:
    """One provider/model pair eligible for a runtime execution attempt."""

    provider: str
    model: str
    runtime_model: str
    discovered_by: str


@dataclass(frozen=True)
class Discovery:
    """Normalized result from one provider adapter."""

    provider: str
    mode: str
    status: str
    candidates: tuple[Candidate, ...] = ()
    detail: str = ""


class ProviderAdapter(Protocol):
    """Contract implemented by each supported provider."""

    provider: str
    mode: str

    def discover(
        self,
        raw_catalog: str,
        configured_models: Sequence[str] = (),
    ) -> Discovery:
        """Return candidates proven by the supplied provider catalog."""


def _configured_filter(models: Sequence[str]) -> set[str] | None:
    """Return an optional policy filter for configured model identifiers."""
    configured = {model.strip() for model in models if model.strip()}
    return configured or None


def _candidate(
    provider: str,
    model: str,
    runtime_prefix: str,
    discovered_by: str,
) -> Candidate:
    """Build normalized runtime metadata for a discovered model."""
    return Candidate(
        provider=provider,
        model=model,
        runtime_model=f"{runtime_prefix}/{model}",
        discovered_by=discovered_by,
    )


def _json_catalog(raw_catalog: str) -> list[dict[str, Any]] | None:
    """Parse an OpenAI-compatible model catalog, failing closed."""
    try:
        payload = json.loads(raw_catalog)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None
    items = payload.get("data")
    if not isinstance(items, list) or not all(
        isinstance(item, dict) for item in items
    ):
        return None
    return [item for item in items if isinstance(item, dict)]


# Catalogs such as NVIDIA's publish embedding, reranking, retrieval, reward
# and safety-classifier models beside chat models, with no type metadata.
# They can never run an OpenCode coding session; every lease that tried one
# (e.g. nvidia/embed-qa-4 in run 44091809870) burned a failover attempt and
# only earned a temporary cooldown. Without explicit "language" metadata, a
# model whose id names one of these non-chat capabilities is not a candidate.
_NON_CHAT_ID = re.compile(
    r"(?:^|[/_.-])(?:[a-z0-9]*embed[a-z0-9]*|rerank[a-z0-9]*|[a-z]*retriever|reward|"
    r"content-safety|safety-guard|[a-z]*guard|clip|nv-ingest|parse|detector|ocr|"
    r"whisper|e5-mistral|bge-m3|stable-diffusion|flux[.-][12]|image-[0-9]+|translate)(?:$|[/_.:-])",
    re.I,
)


def _non_chat_model(model: str, item: dict[str, Any]) -> bool:
    """True for a model id naming a non-chat capability, absent type metadata."""
    return item.get("type") is None and bool(_NON_CHAT_ID.search(model))


_ZERO_PRICES = frozenset({"0", "0.0", "0.00"})
# Requesty's free catalog is the zero-price set published by the provider.
# The tool's live check currently surfaces these ids; the pricing fallback
# below keeps working if Requesty adds or removes a free model.
REQUESTY_FREE_MODELS = frozenset({
    "nvidia/nemotron-3-ultra-550b-a55b",
    "google/gemma-4-31b-it",
    "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning",
    "nvidia/nemotron-3-nano-30b-a3b",
    "nvidia/nemotron-3.5-lightning-30b-a3b",
    "mistral/leanstral-1-5",
    "novita/ling-3.1-flash",
    "nvidia/muse-glimmer-30b",
})

# Google's catalog carries no free flag. Only models with affirmative
# free-tier evidence are admitted; the unavailable list is defense in depth.
# Helium is published free of charge on the free tier (Dec 19 2026 audit).
GEMINI_FREE_TIER_AVAILABLE_MODELS = frozenset({
    "gemini-helium",
})
GEMINI_FREE_TIER_UNAVAILABLE_MODELS = frozenset({
    "gemini-4-argon",
    "gemini-4-carbon",
    "gemini-4-neon",
})


def _zero_priced(item: dict[str, Any]) -> bool:
    pricing = item.get("pricing")
    if isinstance(pricing, dict) and (
        all(str(pricing.get(key)) in _ZERO_PRICES for key in ("prompt", "completion"))
        or all(str(pricing.get(key)) in _ZERO_PRICES for key in ("input", "output"))
    ):
        return True
    return (
        str(item.get("input_price")) in _ZERO_PRICES
        and str(item.get("output_price")) in _ZERO_PRICES
    )


def _published_free_route(provider: str, model: str, item: dict[str, Any]) -> bool:
    """True when a provider publishes this model on its free route.

    Free routes are provider metadata, not a price guess: OpenRouter and
    Token Harbor mark some ids ``:free``, Runcrate sets ``free_tier``, and a
    provider with no free route accepts every published model.
    """
    if provider == "openrouter-free":
        return model.endswith(":free")
    if provider == "blockrun":
        # BlockRun publishes paid and $0 models in one catalog.
        return item.get("billing_mode") == "free" or _zero_priced(item)
    if provider == "kilo-gateway":
        # The Kilo gateway catalog mixes isFree flags with paid siblings;
        # only the affirmative isFree flag is free evidence (zero price can
        # linger after the availability window flips).
        return item.get("isFree") is True
    if provider in ("anyapi", "bazaarlink"):
        # Both catalogs publish paid siblings beside :free zero-price routes.
        return model.endswith(":free") or _zero_priced(item)
    if provider == "mixlayer":
        # Mixlayer exposes one -free zero-price model beside paid siblings.
        return model.endswith("-free") or _zero_priced(item)
    if provider == "runcrate-free":
        return item.get("free_tier") is True
    if provider == "experiential-free":
        return model.endswith(":free")
    if provider == "tokenharbor-free":
        return (
            model.endswith(":free")
            or item.get("free_tier") is True
            or item.get("free") is True
            or item.get("tier") == "free"
            or _zero_priced(item)
        )
    if provider == "routeway-free":
        return model.endswith(":free")
    if provider == "requesty-free":
        return model in REQUESTY_FREE_MODELS or _zero_priced(item)
    if provider == "cheapllm-free":
        # The free beta publishes exactly one model id.
        return model == "deepseek-v4.1-flash-1017"
    if provider == "gemini-free":
        model_id = model.removeprefix("models/")
        return (
            model_id in GEMINI_FREE_TIER_AVAILABLE_MODELS
            and model_id not in GEMINI_FREE_TIER_UNAVAILABLE_MODELS
        )
    if provider == "meta":
        # The Meta lane is pinned to exactly one model by owner rule;
        # catalog siblings are never auto-discovered into the roster.
        return model == META_MODEL
    return True


class OpenAICompatibleAdapter:
    """Discover live provider models, not an approved price/ID roster."""

    mode = "catalog"

    def __init__(self, provider: str, runtime_prefix: str) -> None:
        self.provider = provider
        self.runtime_prefix = runtime_prefix

    def discover(
        self, raw_catalog: str, configured_models: Sequence[str] = (),
    ) -> Discovery:
        items = self._catalog_items(raw_catalog)
        if items is None:
            return Discovery(self.provider, self.mode, "invalid", detail="invalid catalog JSON")

        configured = _configured_filter(configured_models)
        models: set[str] = set()
        for item in items:
            model = item.get("id")
            if not isinstance(model, str) or not model or any(ch.isspace() for ch in model):
                continue
            if configured is not None and model not in configured:
                continue
            # Free-account routes are published by the provider, not inferred
            # from a price or a static model list.
            if not _published_free_route(self.provider, model, item):
                continue
            supported = item.get("supported_parameters")
            if isinstance(supported, list) and "tools" not in supported:
                continue
            item_type = item.get("type")
            # AI21 Gateway proxies Anthropic's /v1/models shape, where chat
            # models are typed "model" instead of OpenAI's "language".
            allowed_types = (
                (None, "language", "model")
                if self.provider == "ai21"
                else (None, "language")
            )
            if item_type not in allowed_types:
                continue
            if _non_chat_model(model, item):
                continue
            models.add(model)

        candidates = tuple(
            _candidate(self.provider, model, self.runtime_prefix, "provider_catalog")
            for model in sorted(models)
        )
        return Discovery(
            provider=self.provider, mode=self.mode,
            status="available" if candidates else "empty",
            candidates=candidates,
            detail=f"provider published {len(candidates)} candidate(s); execution not yet proven",
        )

    def _catalog_items(self, raw_catalog: str) -> list[dict[str, Any]] | None:
        if self.provider != "ai21":
            return _json_catalog(raw_catalog)
        try:
            payload = json.loads(raw_catalog)
        except (json.JSONDecodeError, TypeError):
            return None
        if not isinstance(payload, dict):
            return None
        if isinstance(payload.get("data"), list):
            return _json_catalog(raw_catalog)
        rows = payload.get("models")
        if not isinstance(rows, list):
            return None
        items: list[dict[str, Any]] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            slug = row.get("slug")
            if not isinstance(slug, str) or not slug:
                continue
            if row.get("supported_in_api") is False:
                continue
            if row.get("visibility") not in (None, "list"):
                continue
            items.append({"id": slug, "type": "model"})
        return items


class OpenCodeFreeAdapter:
    """Discover current OpenCode selectors without model-name or price rules."""

    provider = "opencode-free"
    mode = "cli_catalog"

    def discover(
        self, raw_catalog: str, configured_models: Sequence[str] = (),
    ) -> Discovery:
        configured = _configured_filter(configured_models)
        models: set[str] = set()
        for raw_line in raw_catalog.splitlines():
            selector = raw_line.strip()
            if not selector or selector.startswith("#") or "/" not in selector:
                continue
            provider_id, model = selector.split("/", 1)
            if provider_id != "opencode" or not model:
                continue
            if configured is not None and model not in configured:
                continue
            models.add(model)
        candidates = tuple(
            _candidate(self.provider, model, "opencode", "opencode_models")
            for model in sorted(models)
        )
        return Discovery(
            provider=self.provider, mode=self.mode,
            status="available" if candidates else "empty",
            candidates=candidates,
            detail=f"OpenCode published {len(candidates)} candidate(s)",
        )


class RuntimeOnlyAdapter:
    """For a provider with no reliable, non-interactive enumeration contract."""

    mode = "runtime_only"

    def __init__(self, provider: str) -> None:
        self.provider = provider

    def discover(
        self, raw_catalog: str, configured_models: Sequence[str] = (),
    ) -> Discovery:
        del raw_catalog, configured_models
        return Discovery(
            provider=self.provider, mode=self.mode, status="indeterminate",
            detail="requires an actual invocation; no enumerated candidates",
        )


# Credentials and published endpoints are integration metadata, not rosters.
# Any new compatible provider registered there automatically gains discovery.

ADAPTERS: dict[str, ProviderAdapter] = {
    source: OpenAICompatibleAdapter(source, spec.provider)
    for source, spec in PROVIDERS.items()
}
ADAPTERS.update({
    "opencode-free": OpenCodeFreeAdapter(),
    "openrouter-free": OpenAICompatibleAdapter("openrouter-free", "openrouter"),
    "omniroute-free": OpenAICompatibleAdapter("omniroute-free", "omniroute"),
    "kilo-auto": RuntimeOnlyAdapter("kilo-auto"),
})


def discover(
    provider: str,
    raw_catalog: str,
    configured_models: Sequence[str] = (),
) -> Discovery:
    """Discover normalized candidates for one supported provider.

    Raises:
        ValueError: If the provider has no registered adapter.

    """
    adapter = ADAPTERS.get(provider)
    if adapter is None:
        raise ValueError(f"unsupported factory provider: {provider}")
    return adapter.discover(raw_catalog, configured_models)


def main() -> int:
    """Run one adapter and print its normalized JSON result."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--provider", required=True, choices=sorted(ADAPTERS))
    parser.add_argument("--catalog", type=Path)
    parser.add_argument("--configured-model", action="append", default=[])
    args = parser.parse_args()

    raw_catalog = ""
    if args.catalog is not None:
        raw_catalog = args.catalog.read_text(encoding="utf-8", errors="replace")
    result = discover(args.provider, raw_catalog, args.configured_model)
    print(json.dumps(asdict(result), sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
