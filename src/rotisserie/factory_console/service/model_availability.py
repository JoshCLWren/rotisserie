"""Published per-model availability, so ``baste models`` shows the same boundary.

The status job publishes ``model_availability`` beside ``model_exclusions``.
Both come from the same trusted store read. A missing or stale block means the
planner cannot state a boundary; the model row then shows ``unknown``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from rotisserie.factory_console import runtime
from rotisserie.factory_console.github import Obj, obj, timestamp

STALE_AFTER = timedelta(seconds=2 * 840)


@dataclass(frozen=True)
class Availability:
    sources: dict[str, dict[str, dict[str, Any]]]

    def find(self, provider: runtime.Provider, model: str) -> dict[str, Any]:
        """The row for a recorded model, trying the same forms exclusions use."""
        rows = self.sources.get(provider.source, {})
        bare = model.split("/", 1)[-1]
        forms = {model, bare, *(prefix + bare for prefix in provider.prefixes)}
        for form in forms:
            if form in rows:
                return rows[form]
        return {}


def read(stats: Obj, now: datetime) -> Availability | None:
    block = obj(stats.get("model_availability"))
    published = timestamp(block, "generated_at")
    raw = block.get("sources")
    if published is None or now - published > STALE_AFTER or not isinstance(raw, dict):
        return None
    sources: dict[str, dict[str, dict[str, Any]]] = {}
    for source, models in raw.items():
        if not isinstance(models, dict):
            return None
        rows: dict[str, dict[str, Any]] = {}
        for model, item in models.items():
            if not isinstance(model, str) or not isinstance(item, dict):
                return None
            rows[model] = {
                "status": str(item.get("status") or "unknown"),
                "available_after": item.get("available_after"),
                "basis": str(item.get("basis") or ""),
            }
        sources[str(source)] = rows
    return Availability(sources)
