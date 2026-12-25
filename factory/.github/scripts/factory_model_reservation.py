#!/usr/bin/env python3
"""Reserve an ordered provider/model list for one trusted factory assignment.

This runs in the trusted preparation job, which is allowed to read and write the
factory store. The model job never writes the store; it receives the reserved
pairs as a job output and may run only those pairs.

An exact entry locks one ``(source, model)`` pair. A source-wide entry
(``model = "*"``) is used when the trusted job cannot read a source catalog; it
serializes the whole source, which still satisfies the pair invariant.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from factory_model_failover import (
    ExhaustedCandidatesError,
    discover_fleet_catalogs,
    select_next_fleet,
)
from factory_review_model_guard import self_review
from factory_turso_model_reservations import (
    SOURCE_WIDE,
    active,
    for_claim,
    pair_capacity,
    reserve,
)
from factory_work_policy import FIXED_LEASE_TTL_SECONDS


def _json_file(path: Path | None, default: Any) -> Any:
    if path is None:
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def _catalog_files(values: Sequence[str]) -> dict[str, Path]:
    files: dict[str, Path] = {}
    for value in values:
        source, _, raw = value.partition("=")
        if not source or not raw:
            raise ValueError("catalog file must be SOURCE=PATH")
        files[source] = Path(raw)
    return files


def _exact_pair(candidate: Mapping[str, Any], authors: Sequence[str]) -> tuple[str, str] | None:
    source = str(candidate.get("source") or "")
    model = str(candidate.get("model") or "")
    runtime = str(candidate.get("runtime_model") or model)
    if not source or not model:
        return None
    if authors and self_review(runtime, authors):
        return None
    return source, model


def reserve_pairs(
    *,
    repo: str,
    worker: str,
    claim_id: str,
    source: str,
    fleet_sources: Sequence[str],
    exclusions: Mapping[str, list[str]],
    authors: Sequence[str],
    requested_model: str = "auto",
    requested_provider: str = "auto",
    count: int = 2,
    rotation: int = 0,
    ttl: int = FIXED_LEASE_TTL_SECONDS,
    catalog_cache: Path | None = None,
    catalog_files: Mapping[str, Path] | None = None,
    allow_source_wide: bool = True,
) -> list[dict[str, Any]]:
    """Reserve exact pairs first, then one source-wide slot; fail closed on none."""
    if count < 1:
        raise ValueError("reservation count must be positive")
    # A retried trusted preparation reuses its own list instead of stacking a
    # second primary and fallback on top of the claim.
    existing = for_claim(repo, claim_id)
    from factory_model_redline import assignment_target, confirm

    assignment = json.loads(os.environ.get("FACTORY_ASSIGNMENT") or "{}")
    if not isinstance(assignment, dict):
        raise ValueError("invalid trusted assignment")
    target = assignment_target(assignment, source, worker)
    if target is not None:
        # Redline dispatch is exact or nothing, including a trusted prep retry.
        # Never reuse a stale normal fallback or enter the source-wide branch.
        if requested_model != "auto" or requested_provider != "auto" or source not in fleet_sources:
            raise RuntimeError("exact redline not admitted for this assignment")
        catalogs = discover_fleet_catalogs(
            {source}, cache=catalog_cache or Path("/tmp/factory-fleet-catalogs.json"),
            env=os.environ, existing_catalogs=dict(catalog_files or {}),
        )
        pair = confirm(target, catalogs.get(source), exclusions, authors)
        if existing:
            if len(existing) != 1 or any(
                existing[0].get(key) != pair[key] for key in ("source", "model", "runtime_model")
            ) or existing[0].get("worker") != worker:
                raise RuntimeError("existing reservation differs from exact redline")
        elif not reserve(repo, worker, claim_id, source, pair["model"], ttl, pair["runtime_model"]):
            raise RuntimeError("exact redline pair has no remaining reservation capacity")
        return [pair]
    if existing:
        # A retried preparation must not resurrect a cross-pin pair reserved
        # before the Meta pin (or by a stale fleet file): Meta assignments
        # keep only Meta rows, others drop Meta rows unless Meta was pinned.
        from factory_provider_registry import META_SOURCE

        if source == META_SOURCE:
            existing = [row for row in existing if row["source"] == META_SOURCE]
        elif requested_provider != META_SOURCE:
            existing = [row for row in existing if row["source"] != META_SOURCE]
    if existing:
        return [
            {
                "mode": "source" if row["model"] == SOURCE_WIDE else "exact",
                "source": row["source"],
                "model": row["model"],
                "runtime_model": "" if row["model"] == SOURCE_WIDE else row["runtime_model"],
                "selection_reason": "trusted reservation: existing",
            }
            for row in existing
        ]
    if requested_model != "auto":
        pair = (requested_provider if requested_provider != "auto" else source, requested_model)
        from factory_provider_registry import META_MODEL, META_SOURCE

        if pair[0] == META_SOURCE and pair[1] != META_MODEL:
            raise RuntimeError(f"Meta lane is pinned to {META_MODEL}")
        if not reserve(repo, worker, claim_id, pair[0], pair[1], ttl):
            raise RuntimeError(f"requested pair {pair[0]}/{pair[1]} is already reserved")
        return [{"mode": "exact", "source": pair[0], "model": pair[1], "runtime_model": ""}]

    eligible = sorted(set(fleet_sources))
    if requested_provider != "auto":
        # An operator-pinned provider is never widened by reservation selection.
        source = requested_provider
        eligible = [requested_provider] if requested_provider in eligible else []
        if not eligible:
            raise RuntimeError(f"pinned provider {requested_provider} is not admitted")
    # Owner pin: Meta assignments never pre-reserve another provider's pair,
    # and Meta is never pre-reserved for another provider's assignment. An
    # explicitly pinned provider was folded into `source` above, so a Meta
    # pin arrives here as assigned Meta and stays admissible.
    from factory_provider_registry import META_SOURCE, restrict_failover_sources

    eligible = sorted(restrict_failover_sources(source, eligible))
    if source == META_SOURCE:
        count = 1
    if not eligible:
        raise RuntimeError("trusted fleet admission is empty")
    cache = catalog_cache or Path("/tmp/factory-fleet-catalogs.json")
    catalogs = discover_fleet_catalogs(
        set(eligible),
        cache=cache,
        env=__import__("os").environ,
        existing_catalogs=dict(catalog_files or {}),
    )
    active_rows = active(repo)
    occupied = Counter(
        (str(row["source"]), str(row["model"]))
        for row in active_rows
        if row["model"] != SOURCE_WIDE and row["claim_id"] != claim_id
    )
    full = {
        pair
        for pair, size in occupied.items()
        if size >= pair_capacity(repo, pair[0], pair[1])
    }
    # Prefer unused models before sharing spare capacity on an occupied pair.
    sharing = False
    attempted: set[tuple[str, str]] = set()
    blocked = {
        str(row["source"])
        for row in active_rows
        if row["model"] == SOURCE_WIDE and row["claim_id"] != claim_id
    }
    pairs: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()

    while len(pairs) < count:
        try:
            candidate = select_next_fleet(
                worker, source, attempted | (full if sharing else occupied.keys()),
                blocked, exclusions, catalogs, set(eligible),
                rotation=rotation,
                # Diversify the fallback: a same-source pair shares the
                # primary's credential, so an account-scoped refusal burns
                # both. Prefer another source; same source is last resort.
                avoid_sources=frozenset(pair["source"] for pair in pairs),
            )
        except ExhaustedCandidatesError:
            if not sharing and full != occupied.keys():
                sharing = True
                continue
            break
        pair = (str(candidate["source"]), str(candidate["model"]))
        if pair in seen or _exact_pair(candidate, authors) is None:
            attempted.add(pair)
            continue
        runtime_model = str(candidate.get("runtime_model") or pair[1])
        if reserve(repo, worker, claim_id, pair[0], pair[1], ttl, runtime_model):
            pairs.append(
                {
                    "mode": "exact",
                    "source": pair[0],
                    "model": pair[1],
                    "runtime_model": runtime_model,
                    "selection_reason": (
                        "trusted reservation: primary"
                        if not pairs
                        else "trusted reservation: fallback"
                    ),
                }
            )
            seen.add(pair)
        else:
            attempted.add(pair)

    if not pairs and allow_source_wide:
        order = [source, *(s for s in eligible if s != source)]
        for candidate_source in order:
            if candidate_source in blocked:
                continue
            if reserve(repo, worker, claim_id, candidate_source, SOURCE_WIDE, ttl):
                pairs.append(
                    {"mode": "source", "source": candidate_source, "model": SOURCE_WIDE,
                     "runtime_model": ""}
                )
                break
    if not pairs:
        raise RuntimeError("no provider/model pair could be reserved")
    return pairs


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--worker", required=True)
    parser.add_argument("--claim-id", required=True)
    parser.add_argument("--source", default="auto")
    parser.add_argument("--fleet-sources-file", type=Path, required=True)
    parser.add_argument("--exclusions-file", type=Path, required=True)
    parser.add_argument("--review-authors", default="[]")
    parser.add_argument("--requested-model", default="auto")
    parser.add_argument("--requested-provider", default="auto")
    parser.add_argument("--count", type=int, default=2)
    parser.add_argument("--rotation", type=int, default=0)
    parser.add_argument("--ttl", type=int, default=FIXED_LEASE_TTL_SECONDS)
    parser.add_argument("--catalog-cache", type=Path)
    parser.add_argument("--catalog-file", action="append", default=[])
    args = parser.parse_args(argv)
    try:
        authors = json.loads(args.review_authors or "[]")
        if not isinstance(authors, list) or not all(isinstance(item, str) for item in authors):
            raise ValueError("review authors must be a JSON string array")
        source = args.source
        if source == "auto":
            from factory_worker_slots import all_identities

            source = all_identities().get(args.worker, "")
            if not source:
                raise ValueError("worker is not in the current slot map")
        pairs = reserve_pairs(
            repo=args.repo,
            worker=args.worker,
            claim_id=args.claim_id,
            source=source,
            fleet_sources=_json_file(args.fleet_sources_file, []),
            exclusions=_json_file(args.exclusions_file, {}),
            authors=authors,
            requested_model=args.requested_model,
            requested_provider=args.requested_provider,
            count=args.count,
            rotation=args.rotation,
            ttl=args.ttl,
            catalog_cache=args.catalog_cache,
            catalog_files=_catalog_files(args.catalog_file),
        )
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"factory model reservation: {exc}", file=sys.stderr)
        print(json.dumps({"pairs": [], "reason": str(exc)}, separators=(",", ":")))
        return 1
    print(json.dumps({"pairs": pairs}, separators=(",", ":"), sort_keys=True))
    return 0


if __name__ == "__main__":
    with __import__("contextlib").suppress(ImportError):
        __import__("factory_crash").install()
    raise SystemExit(main())
