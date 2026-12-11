#!/usr/bin/env python3
"""Temporary preference for an eager model offer (a free promo, a hot launch).

An operator boost names one ``(source, model)`` pair and, optionally, when it
expires. While active the pair is tried ahead of every other candidate: fleet
selection visits a boosted source first, the source selector narrows to the
boosted model, and the model is no longer treated as proven bad.

The one-worker-per-pair invariant (ADR 0001) still holds, so a boost keeps that
pair continuously busy instead of stacking workers on it. Capacity cooldowns
(provider throttle, quota) still apply: a boost is a preference, not a license
to hammer a refusing account.

The list lives in the ``FACTORY_BOOSTED_MODELS`` repository variable, which
every factory workflow receives inside ``FACTORY_REPO_VARS``. The console
writes it; ``baste models PROVIDER`` shows it.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

BOOSTS_VAR = "FACTORY_BOOSTED_MODELS"
REPO_VARS_ENV = "FACTORY_REPO_VARS"
MAX_BOOSTS = 25


class BoostError(ValueError):
    """A boost entry is malformed or names something the fleet cannot use."""


@dataclass(frozen=True)
class Boost:
    source: str
    model: str
    until: int | None
    reason: str

    def active(self, now_epoch: int) -> bool:
        return self.until is None or now_epoch < self.until

    def to_dict(self) -> dict[str, object]:
        return {
            "source": self.source,
            "model": self.model,
            "until": self.until,
            "until_iso": (
                datetime.fromtimestamp(self.until, UTC).isoformat() if self.until else None
            ),
            "reason": self.reason or None,
        }


def _until(value: object) -> int | None:
    if value in (None, "", 0):
        return None
    if isinstance(value, bool):
        raise BoostError("boost until must be a timestamp or ISO date")
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip()
    if text.isdecimal():
        return int(text)
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        raise BoostError(f"boost until is not a timestamp: {value!r}") from None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return int(parsed.timestamp())


def _entry(value: object) -> Boost:
    if not isinstance(value, Mapping):
        raise BoostError("each boost must be an object")
    source = str(value.get("source") or "")
    model = str(value.get("model") or "")
    if not source or not model or source == "*" or model == "*":
        raise BoostError("each boost needs a concrete source and model")
    if len(source) > 80 or len(model) > 160:
        raise BoostError("boost source or model is too long")
    return Boost(source, model, _until(value.get("until")), str(value.get("reason") or "")[:200])


def parse(raw: object) -> tuple[Boost, ...]:
    """Parse the stored variable; an empty value means no boost."""
    if raw in (None, ""):
        return ()
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except ValueError:
            raise BoostError("FACTORY_BOOSTED_MODELS is not valid JSON") from None
    else:
        parsed = raw
    if not isinstance(parsed, list):
        raise BoostError("FACTORY_BOOSTED_MODELS must be a list")
    found = tuple(_entry(value) for value in parsed[:MAX_BOOSTS])
    keys = [(item.source, item.model) for item in found]
    if len(set(keys)) != len(keys):
        raise BoostError("FACTORY_BOOSTED_MODELS names the same pair twice")
    return found


def serialize(found: tuple[Boost, ...]) -> str:
    if not found:
        return ""
    return json.dumps(
        [
            {
                "source": item.source,
                "model": item.model,
                "until": item.until,
                "reason": item.reason,
            }
            for item in found
        ],
        sort_keys=True,
        separators=(",", ":"),
    )


def raw_value(env: Mapping[str, str] | None = None) -> object:
    values = os.environ if env is None else env
    direct = values.get(BOOSTS_VAR)
    if direct not in (None, ""):
        return direct
    try:
        repository = json.loads(values.get(REPO_VARS_ENV) or "{}")
    except ValueError:
        return ""
    return repository.get(BOOSTS_VAR, "") if isinstance(repository, Mapping) else ""


def snapshot(env: Mapping[str, str] | None = None) -> tuple[Boost, ...]:
    return parse(raw_value(env))


def model_forms(model: str) -> frozenset[str]:
    """The shown ``provider/model`` ID and the bare catalog ID the runtime uses."""
    return frozenset({model, model.split("/", 1)[1]}) if "/" in model else frozenset({model})


def active(
    now_epoch: int | None = None, env: Mapping[str, str] | None = None
) -> dict[tuple[str, str], Boost]:
    now = int(time.time()) if now_epoch is None else now_epoch
    found: dict[tuple[str, str], Boost] = {}
    for item in snapshot(env):
        if not item.active(now):
            continue
        for form in model_forms(item.model):
            found[(item.source, form)] = item
    return found


def is_boosted(
    source: str,
    model: str,
    now_epoch: int | None = None,
    env: Mapping[str, str] | None = None,
) -> bool:
    return (source, model) in active(now_epoch, env)


def worker_evidence(
    window: Sequence[str], health: Mapping[str, object]
) -> tuple[dict[str, dict[str, object]], list[str]]:
    """Jev's per-worker evidence with the boost flag, and the boosted options.

    A boost is an operator directive: while a boosted worker is in the window,
    Jev chooses only among that source's workers. Its confidence gate still
    applies, and without a boost the whole window is returned unchanged.
    """
    from factory_worker_slots import resolve

    boosted = {source for (source, _model) in active()}
    roster: dict[str, str] = {}
    for worker in window:
        try:
            roster[worker] = resolve(worker).source
        except ValueError:
            roster[worker] = "unknown"
    metrics: dict[str, list[Mapping[str, object]]] = {}
    rows = health.get("workers")
    if isinstance(rows, list):
        for row in rows:
            if isinstance(row, Mapping) and str(row.get("worker")) in window:
                metrics.setdefault(str(row["worker"]), []).append(row)
    evidence: dict[str, dict[str, object]] = {}
    for worker in window:
        found = metrics.get(worker, [])
        evidence[worker] = {
            "source": roster[worker],
            # Model identity is observed from execution records, never a pin.
            "model": next((str(row.get("model")) for row in found if row.get("model")), ""),
            "attempts": sum(int(row.get("attempts") or 0) for row in found),
            "productive": sum(int(row.get("productive") or 0) for row in found),
            "completed": sum(int(row.get("completed") or 0) for row in found),
            "failures": sum(int(row.get("failures") or 0) for row in found),
            "boosted": roster[worker] in boosted,
        }
    options = [worker for worker in window if roster[worker] in boosted]
    return evidence, options or list(window)
