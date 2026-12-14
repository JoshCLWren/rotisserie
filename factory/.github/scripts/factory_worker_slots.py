#!/usr/bin/env python3
"""Derive durable factory worker identities from provider integrations.

Model IDs are never inputs to slot identity, and no checked-in roster or
expected-worker lock is loaded. Source names and endpoints are protocol
integration metadata; runtime catalogs determine executable model candidates.
"""

from __future__ import annotations

import argparse
import functools
import hashlib
import json
import os
from collections.abc import Mapping
from dataclasses import dataclass

try:
    from factory_capacity_policy import omniroute_enabled as _omniroute_enabled
except ImportError:  # trusted staged copies may carry only this module

    def _omniroute_enabled(raw: str | None = None) -> bool:
        value = raw if raw is not None else os.environ.get("FACTORY_OMNIROUTE_ENABLED", "off")
        return value.strip().lower() in {"1", "on", "true", "yes"}


from factory_provider_registry import PROVIDERS

# These are OpenCode-native execution integrations rather than OpenAI-compatible
# endpoints. They are not model identifiers or a list of permitted models.
# ``omniroute-free`` is offered only while its explicit enable gate is on.
NATIVE_SOURCES = ("opencode-free", "openrouter-free", "kilo-auto", "omniroute-free")
# Declarative per-source delivery markers, next to the source list above.
# A review-preferred source has proven semantic-review delivery and its
# workers are tried first for review-stage targeted dispatch (ordering only;
# the independence filter in candidate selection stays authoritative).
# ``opencode-free`` is the privileged OpenCode Go/Zen lane: the factory's
# operator-pinned manual model (``opencode-go/hy4-flash-free``) and first
# catalog preference both draw from it (factory_opencode_go.py).
REVIEW_PREFERRED_SOURCES = frozenset({"opencode-free"})
IDENTITY_NAMESPACE = 1_000_000_000_000
IDENTITY_MULTIPLIER = 100
MAX_SLOTS_PER_SOURCE = 99
# Generous bounded fetch for filter-then-cap dispatch: roughly one full
# default slot round (12 slots per provider x ~22 offered sources), rounded
# to a round bound. It exists only to bound eligibility reads per tick;
# filters run over the whole fetched window before any per-source or global
# cap, so it must stay far above a tick's dispatch ceiling, never encode one.
OFFER_FETCH_LIMIT = 200


@dataclass(frozen=True)
class WorkerSlot:
    worker: str
    source: str
    index: int
    scheduler: str = "dispatcher"

    def as_record(self) -> dict[str, str]:
        return {
            "worker": self.worker,
            "source": self.source,
            "minute": str((self.index * 5) % 60),
            "scheduler": self.scheduler,
            "display_name": f"{self.source} catalog slot {self.index + 1}",
        }


def source_review_preferred(source: str) -> bool:
    """Whether a source is marked proven for semantic-review delivery.

    Union of both carriers: a registry ``review_preferred`` marker or
    membership in ``REVIEW_PREFERRED_SOURCES`` counts; neither carrier
    silently overrides the other.
    """
    spec = PROVIDERS.get(source)
    if spec is not None and spec.review_preferred:
        return True
    return source in REVIEW_PREFERRED_SOURCES


def sources() -> tuple[str, ...]:
    """Discover integrated providers, not models or a curated worker inventory."""
    return tuple(sorted({*PROVIDERS, *NATIVE_SOURCES}))


def offered_sources(env: Mapping[str, str] | None = None) -> tuple[str, ...]:
    """Return sources that may consume offer and rotation capacity now.

    A source behind an explicit enable gate stays out of the offer while it is
    off, so it never displaces a live source's slot. Resolution and identity
    stay available for explicit operator requests and historical leases.
    """
    values = os.environ if env is None else env
    names = set(sources())
    if not _omniroute_enabled(values.get("FACTORY_OMNIROUTE_ENABLED", "off")):
        names.discard("omniroute-free")
    return tuple(sorted(names))


def slot_count(env: Mapping[str, str] | None = None) -> int:
    """Provider concurrency capacity controls slots, not the model catalog size."""
    values = os.environ if env is None else env
    raw = values.get("FACTORY_SLOTS_PER_PROVIDER")
    if raw is None and env is None:
        # Operator-configured repository variable (rotisserie factory settings).
        # Read inline: trusted staged copies of this module stand alone.
        try:
            variables = json.loads(values.get("FACTORY_REPO_VARS") or "{}")
        except ValueError:
            variables = {}
        # Unset repository variables arrive as "" and mean the default.
        if isinstance(variables, dict) and str(variables.get("FACTORY_SLOTS_PER_PROVIDER") or ""):
            raw = str(variables["FACTORY_SLOTS_PER_PROVIDER"])
    raw = "12" if raw is None else raw
    try:
        slots = int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError("factory slot capacity must be a positive integer") from exc
    if not 1 <= slots <= MAX_SLOTS_PER_SOURCE:
        raise ValueError("factory slot capacity out of supported range")
    return slots


def worker_id(source: str, index: int) -> str:
    """Content-independent, stable decimal lease/label identity."""
    if source not in sources():
        raise ValueError(f"unknown factory integration: {source}")
    if not 0 <= index < MAX_SLOTS_PER_SOURCE:
        raise ValueError("factory slot index out of bounds")
    namespace = int.from_bytes(hashlib.sha256(source.encode()).digest()[:4], "big")
    return str(IDENTITY_NAMESPACE + namespace * IDENTITY_MULTIPLIER + index)


def slots(env: Mapping[str, str] | None = None) -> tuple[WorkerSlot, ...]:
    count = slot_count(env)
    values = tuple(
        WorkerSlot(worker_id(source, index), source, index)
        for source in sources()
        for index in range(count)
    )
    if len({item.worker for item in values}) != len(values):
        raise ValueError("worker identities collided across provider integrations")
    return values


def operator_slots(source: str) -> tuple[WorkerSlot, ...]:
    """Extra identities an operator-forced request may use beyond capacity.

    Configured capacity paces automatic scheduling only. When every regular
    worker for a provider is busy, an operator-forced request takes the next
    of these stable identities instead of being refused.
    """
    if source not in sources():
        raise ValueError(f"unknown factory integration: {source}")
    count = slot_count()
    return tuple(
        WorkerSlot(worker_id(source, index), source, index, scheduler="operator")
        for index in range(count, MAX_SLOTS_PER_SOURCE)
    )


@functools.cache
def all_identities() -> dict[str, str]:
    """Every valid worker identity, regular or operator overflow, to its source."""
    return {
        worker_id(source, index): source
        for source in sources()
        for index in range(MAX_SLOTS_PER_SOURCE)
    }


def resolve(worker: str, env: Mapping[str, str] | None = None) -> WorkerSlot:
    """Resolve a regular or operator overflow slot; never infer a model ID."""
    for item in slots(env):
        if item.worker == worker:
            return item
    for source in sources():
        for index in range(MAX_SLOTS_PER_SOURCE):
            if worker_id(source, index) == worker:
                return WorkerSlot(worker, source, index, scheduler="operator")
    raise ValueError("unknown or inactive worker slot")


def offer(tick: int, env: Mapping[str, str] | None = None, limit: int = 0) -> list[str]:
    """Rotate by source, then slot; capability and health filters run afterward.

    Redline priority is applied after hard admission and ordinary ranking. A
    positive ``limit`` is an API-safety fetch bound only (see
    ``OFFER_FETCH_LIMIT``): downstream credential, quota, health and budget
    filters run over the entire fetched window before any per-source or
    global cap, so an eligible worker is never hidden behind an unhealthy
    window-top by a tick-sized window. Rotation still advances the offset
    each tick.
    """
    count = slot_count(env)
    source_names = list(offered_sources(env))
    rotated = source_names[tick % len(source_names) :] + source_names[: tick % len(source_names)]
    offset = (tick // len(source_names)) % count
    values = [
        worker_id(source, (offset + index) % count) for index in range(count) for source in rotated
    ]
    return values[:limit] if limit > 0 else values


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("list", "resolve", "offer", "sources"))
    parser.add_argument("--worker")
    parser.add_argument("--tick", type=int, default=0)
    parser.add_argument("--limit", type=int, default=0)
    args = parser.parse_args()
    try:
        if args.command == "sources":
            value = list(sources())
        elif args.command == "list":
            value = [item.as_record() for item in slots()]
        elif args.command == "resolve":
            if not args.worker:
                parser.error("--resolve requires --worker")
            value = resolve(args.worker).as_record()
        else:
            value = offer(args.tick, limit=args.limit)
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(value, separators=(",", ":"), sort_keys=True))
    return 0


if __name__ == "__main__":
    with __import__("contextlib").suppress(ImportError):
        __import__("factory_crash").install()
    raise SystemExit(main())
