"""Explain why scheduled stale-PR recovery uses deterministic preservation."""

from __future__ import annotations

import os

from factory_jev_shadow import selective_budget_cents


def stale_advice_unavailable_reason() -> str:
    """A configured allowance is not a transport-enforced pre-request cap."""
    if not os.environ.get("OPENROUTER_JEV_API_KEY"):
        return "missing dedicated Jev key"
    if selective_budget_cents() <= 0:
        return "selective Jev budget not authorized"
    # Jev reports usage only after a request. Even the first request could
    # exceed the entire allowance, before any per-batch accounting can help.
    return "Jev cannot enforce a pre-request spending cap"
