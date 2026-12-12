#!/usr/bin/env python3
"""Temporary preference for an eager model offer (a free promo, a hot launch).

A time-boxed redline targets a particular free route on a bounded set of
regular worker slots. A target is intent, not evidence: trusted preparation
checks the current catalog, remaining capacity and hard stops before reserving
that exact pair. There is no source-wide redline or substitute model.

The list lives in the ``FACTORY_BOOSTED_MODELS`` repository variable, which
every factory workflow receives inside ``FACTORY_REPO_VARS``. The console
writes it; ``baste models PROVIDER`` shows it.
"""

from __future__ import annotations

import json
import os
import sys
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


def worker_targets(env: Mapping[str, str] | None = None) -> dict[str, Boost]:
    """Map exact active intents to bounded regular slots, not overflow workers.

    Interleave offers before filling their additional concurrency slots. Slot
    identity and stored order are stable for the same configuration. The
    reservation layer independently checks the live price and capacity.
    """
    now = int(time.time())
    found = [b for b in snapshot(env) if b.until is not None and b.active(now)]
    if not found:
        return {}
    from factory_model_redline import hard_free_route
    from factory_settings import integer
    from factory_worker_slots import offered_sources, slot_count, worker_id

    by_source: dict[str, list[Boost]] = {}
    offered = set(offered_sources(env))
    for b in found:
        if b.source in offered and hard_free_route(b.source, b.model):
            by_source.setdefault(b.source, []).append(b)
    cap = integer("FACTORY_MODEL_CONCURRENCY", 2, env)
    return {
        worker_id(source, index): candidate
        for source, items in by_source.items()
        for index, candidate in enumerate((items * cap)[:slot_count(env)])
    }


def targets_for_worker(
    source: str, worker: str, env: Mapping[str, str] | None = None
) -> tuple[Boost, ...]:
    target = worker_targets(env).get(worker)
    return (target,) if target and target.source == source else ()


def mark_assignment(context: dict[str, object]) -> dict[str, object]:
    """Snapshot exact intent on automatic coding assignments passed to Entry."""
    target = worker_targets().get(str(context.get("worker")))
    if target is None or context.get("action") == "verify":
        return context
    if context.get("stage") == "factory:review":
        authors = context.get("head_author_models")
        if isinstance(authors, (list, tuple, set, frozenset)) and authors:
            from factory_review_policy import same_actual_model

            if any(same_actual_model(target.model, str(author)) for author in authors):
                print(
                    f"[factory-boost] review for {context.get('kind')}:{context.get('number')} "
                    f"skips redline {target.model}: a recorded author holds it",
                    file=sys.stderr,
                )
                return context
    return {**context, "redline": {
        "source": target.source, "model": target.model, "until": target.until,
    }}


def worker_evidence(
    window: Sequence[str], health: Mapping[str, object]
) -> tuple[dict[str, dict[str, object]], list[str]]:
    """Jev's per-worker evidence with the boost flag, and the boosted options.

    Only slots carrying exact intent in the already-filtered window can be
    promoted. Historical model observations are never the target identity.
    """
    from factory_worker_slots import resolve

    targets = worker_targets()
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
            "boosted": worker in targets,
            "redline_model": targets[worker].model if worker in targets else None,
        }
    options = [worker for worker in window if worker in targets]
    return evidence, options or list(window)
