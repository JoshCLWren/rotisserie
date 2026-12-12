"""Console exact-model prefixes for the OpenCode Go and Zen routes."""

from __future__ import annotations

import pytest

from rotisserie.factory_console import runtime
from rotisserie.factory_console.service import catalog, fleet


def test_opencode_provider_exposes_both_exact_route_prefixes() -> None:
    assert runtime.resolve_provider("opencode-go").model_prefixes == (
        "opencode-go/",
        "opencode/",
    )
    assert runtime.resolve_provider("openrouter-free").model_prefixes == ("openrouter/",)


def test_provider_prefix_fields_are_symmetric() -> None:
    derived_prefixes = runtime.Provider("k", "s", "n", "x/", ())
    assert derived_prefixes.model_prefixes == ("x/",)
    derived_primary = runtime.Provider("k", "s", "n", "", (), "", ("x/",))
    assert derived_primary.model_prefix == "x/"


def test_full_model_id_qualifies_bare_models_with_the_primary_route() -> None:
    provider = runtime.resolve_provider("opencode-go")
    assert fleet.full_model_id(provider, "subq-savant-1.4-free") == (
        "opencode-go/subq-savant-1.4-free"
    )
    assert fleet.full_model_id(provider, "opencode-go/subq-savant-1.4-free") == (
        "opencode-go/subq-savant-1.4-free"
    )
    assert fleet.full_model_id(provider, "opencode/subq-savant-1.4-free") == (
        "opencode/subq-savant-1.4-free"
    )


def test_discover_models_lists_both_opencode_routes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        catalog,
        "opencode_catalog",
        lambda: ["opencode-go/a-free", "opencode/b-free", "openrouter/c:free"],
    )
    monkeypatch.setattr(runtime, "published_models", lambda provider: [])
    provider = runtime.resolve_provider("opencode-go")
    assert [model for model, _ in catalog.discover_models(provider)] == [
        "opencode-go/a-free",
        "opencode/b-free",
    ]
