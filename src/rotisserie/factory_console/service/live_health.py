"""Current cooldown evidence, independent of the published reliability counts."""

from __future__ import annotations

from datetime import datetime
from typing import cast

from rotisserie.factory_console.github import GitHub, Obj, items, obj, string, timestamp
from rotisserie.factory_console.service import backoffs
from rotisserie.factory_console.service.sync import store_configured
from rotisserie.factory_console.tracker import Clock


def read_current(github: GitHub, clock: Clock, *, via: str = "direct") -> Obj | None:
    """Read through an existing trusted boundary; never use historical health as live.

    ``direct`` uses this machine's store connection only. A report must not
    start a workflow run just to render, so it returns None rather than
    dispatching one. ``github`` is the caller explicitly asking to start the
    adopter's label claim workflow and wait for it.
    """
    if via not in ("direct", "github"):
        raise ValueError("via must be direct or github")
    try:
        if store_configured():
            data = backoffs.read_direct(github.repo)
        elif via == "github":
            workflow = obj(github.repo_api(f"actions/workflows/{backoffs.LABEL_WORKFLOW}"))
            if string(workflow, "state") != "active":
                return None
            data = backoffs.read_via_github(github, clock)
            if obj(cast(Obj, data).get("bridge")).get("conclusion") != "success":
                return None
        else:
            return None
    except RuntimeError, OSError, ValueError:
        return None
    found = cast(Obj, data)
    if (
        found.get("schema_version") != 1
        or not isinstance(found.get("providers"), dict)
        or timestamp(found, "generated_at") is None
    ):
        return None
    return found


def model_health(snapshot: Obj | None, source: str, model: str, now: datetime) -> tuple[Obj, bool]:
    """Report active exact-pair/account restrictions, not a claim of provider uptime."""
    if snapshot is None:
        return {"status": "unknown"}, False
    provider = obj(obj(snapshot.get("providers")).get(source))
    exact = [row for row in items(provider, "health") if row.get("model") == model]
    hot = any(
        row.get("kind") == "model" and row.get("model") == model
        for row in items(provider, "kept_hot")
    )
    if any(row.get("status") == "retired" for row in exact):
        return {"status": "retired"}, hot
    waits = [
        *exact,
        *(
            row
            for row in items(provider, "fibonacci")
            if row.get("kind") == "model"
            and row.get("model") == model
            and not row.get("quota_caused")
        ),
        *(
            row
            for row in items(provider, "capacity")
            if row.get("scope") == "account" or row.get("model") == model
        ),
    ]
    deadlines = [
        until for row in waits if (until := timestamp(row, "until")) is not None and until > now
    ]
    if deadlines:
        return {"status": "cooling", "cooldown_until": max(deadlines).isoformat()}, hot
    if any(
        row.get("scope") == "pool"
        and (until := timestamp(row, "until")) is not None
        and until > now
        for row in items(provider, "capacity")
    ):
        return {"status": "pool limited (eligibility unknown)"}, hot
    return {"status": "no active cooldown"}, hot
