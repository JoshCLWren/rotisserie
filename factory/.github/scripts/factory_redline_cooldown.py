"""Separate scheduler penalties from hard exclusions for an exact redline attempt.

The normal exclusion lists are never weakened. The trusted store adds positive
sidecars only for boosts it checked. Unknown, mixed, provider-attested or
operator-imposed blockers win. Reading these facts never updates backoff state.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from factory_fleet_switch import disabled_models, disabled_providers
from factory_model_boost import active

# Only outcomes unambiguously internal to the scheduler can be waived.
# provider_failure is ambiguous (e.g. a legacy record of HTTP 401).
SOFT_OUTCOMES = frozenset(
    {"work_failure", "agent_timeout", "environment_failure", "control_plane_failure"}
)
CHECKED = "@redline_checked_sources"
BLOCKED = "@redline_blocked_sources"
SOFT = "@redline_soft:"


def _catalog_id(source: str, model: str) -> str:
    # Strip only the adapter's actual runtime prefix, never a vendor segment.
    from factory_manual_model import ManualModelUnavailable, runtime_prefix

    if source == "opencode-free":
        from factory_opencode_go import PROVIDER, ZEN_PROVIDER

        prefixes = (f"{PROVIDER}/", f"{ZEN_PROVIDER}/")
    else:
        try:
            prefixes = (runtime_prefix(source),)
        except ManualModelUnavailable:
            return model
    return next((model[len(p) :] for p in prefixes if model.startswith(p)), model)


class Projection:
    """Accumulate typed evidence while the regular store export reads its rows."""

    def __init__(self) -> None:
        self.pairs = {(b.source, _catalog_id(b.source, b.model)) for b in active().values()}
        self.soft: set[tuple[str, str]] = set()
        self.hard: set[tuple[str, str]] = set()

    def observe(self, source: str, model: str, outcome: Any, *, held: bool = False) -> None:
        pair = source, _catalog_id(source, model)
        if pair in self.pairs:
            (self.soft if not held and outcome in SOFT_OUTCOMES else self.hard).add(pair)

    def annotate(
        self, excluded: dict[str, list[str]], accounts: Mapping[str, Mapping[str, Any]]
    ) -> None:
        sources = {source for source, _ in self.pairs}
        if not sources:
            return
        excluded[CHECKED] = sorted(sources)
        hard_accounts = {
            source
            for source, row in accounts.items()
            if row.get("outcome") not in SOFT_OUTCOMES or row.get("suspended") is True
        }
        if blocked := sources.intersection(hard_accounts | disabled_providers()):
            excluded[BLOCKED] = sorted(blocked)
        switches = {(s, _catalog_id(s, m)) for s, m in disabled_models()}
        for source, model in sorted(self.soft - self.hard - switches):
            excluded.setdefault(SOFT + source, []).append(model)


def redline_blocked(source: str, model: str, exclusions: Mapping[str, list[str]]) -> bool:
    """An exact redline requires trusted capacity evidence and no hard blocker.

    This does not prove a model is free, present, or has unused reservation
    capacity. The caller must independently verify those at acquisition.
    """
    if source not in exclusions.get(CHECKED, ()) or source in exclusions.get(BLOCKED, ()):
        return True
    identity = _catalog_id(source, model)
    if not any(
        b.source == source and _catalog_id(source, b.model) == identity for b in active().values()
    ):
        return True
    if source in disabled_providers() or any(
        s == source and _catalog_id(s, m) == identity for s, m in disabled_models()
    ):
        return True
    excluded = {_catalog_id(source, name) for name in exclusions.get(source, ())}
    return identity in excluded and identity not in exclusions.get(SOFT + source, ())


def model_exclusions(
    source: str, exclusions: Mapping[str, list[str]], *, redline_model: str | None = None
) -> set[str]:
    """Normal selector exemptions: none. Exact boosted attempt: only its typed soft row."""
    found = set(exclusions.get(source, ()))
    if redline_model is None:
        return found
    identity = _catalog_id(source, redline_model)
    if redline_blocked(source, redline_model, exclusions):
        return found | {identity, redline_model}
    return {name for name in found if _catalog_id(source, name) != identity}
