"""Worker-metrics rows fetched once per roster pass, aggregated per call.

``rank_workers`` and ``stats`` re-read ``factory_worker_metrics`` on every
call: the dispatch pipeline ranks once, then Jev reads stats in two steps.
The dispatcher runs each as its own process, so an in-process memo cannot
span the pass. When the roster job exports ``FACTORY_ROSTER_METRICS_CACHE``
in its private temp directory, the first caller publishes the raw per-model
rows and later callers reuse them for at most ``TTL_SECONDS``.

The bound is the same 60 seconds the review-abort cache (#484), the holds
cache (#585) and the exclusions cache (#587) use in this job's roster step.
Both consumers are advisory ranking/display inputs: `rank_scores` recomputes
the per-worker productive/attempts sums from the raw rows per call, and
`stats_workers` re-sorts and re-limits per call. Lease acquisition never
reads worker metrics, and Jev selection revalidates eligibility live, so
the bound cannot change an authorization outcome. Without the env var
every call reads the store live, exactly as before.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

import factory_turso_core as core

TTL_SECONDS = 60
ENV_VAR = "FACTORY_ROSTER_METRICS_CACHE"
STATS_LIMIT = 100


def metrics_rows(
    db: core.Store, repo: str, now: float | None = None
) -> list[dict[str, Any]]:
    """Raw per-(worker, source, model) metric rows, best-first like `stats` reads them."""

    def fetch() -> list[dict[str, Any]]:
        return db.read(
            "SELECT worker, source, model, attempts, productive, completed, failures"
            " FROM factory_worker_metrics WHERE repo = :repo"
            " ORDER BY productive DESC, attempts DESC",
            {"repo": repo},
        )

    moment = time.time() if now is None else now
    return _load(repo, moment, fetch)


def rank_scores(
    rows: Iterable[dict[str, Any]], workers: Iterable[str]
) -> dict[str, tuple[int, int]]:
    """Per-worker (productive, attempts) sums — the aggregate `rank_workers` read before."""
    wanted = set(workers)
    scores: dict[str, tuple[int, int]] = {}
    for row in rows:
        worker = str(row["worker"])
        if worker not in wanted:
            continue
        productive, attempts = scores.get(worker, (0, 0))
        scores[worker] = (productive + int(row["productive"]), attempts + int(row["attempts"]))
    return scores


def stats_workers(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """The stats top-100: productive DESC, attempts DESC, stable within ties."""
    return sorted(
        rows, key=lambda row: (-int(row["productive"]), -int(row["attempts"]))
    )[:STATS_LIMIT]


def _valid(payload: Any) -> bool:
    return isinstance(payload, list) and all(
        isinstance(row, dict)
        and isinstance(row.get("worker"), str)
        and type(row.get("attempts")) is int
        and type(row.get("productive")) is int
        and type(row.get("completed")) is int
        and type(row.get("failures")) is int
        for row in payload
    )


def _load(
    repo: str, now: float, fetch: Callable[[], list[dict[str, Any]]]
) -> list[dict[str, Any]]:
    """The roster-cached payload when fresh and well-formed, else ``fetch()``."""
    filename = os.environ.get(ENV_VAR)
    cache = Path(filename) if filename else None
    if cache is not None:
        saved = _read(cache, repo, now)
        if saved is not None:
            return saved
    payload = fetch()
    if cache is not None and _valid(payload):
        _publish(cache, {"at": now, "repo": repo, "payload": payload})
    return payload


def _read(cache: Path, repo: str, now: float) -> list[dict[str, Any]] | None:
    try:
        saved = json.loads(cache.read_text())
        at = saved["at"]
        payload = saved["payload"]
        if (
            saved["repo"] == repo
            and type(at) in (int, float)
            and 0 <= now - at < TTL_SECONDS
            and _valid(payload)
        ):
            return payload
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def _publish(cache: Path, envelope: dict[str, Any]) -> None:
    # No artifacts, database writes or inter-job sharing. Failures fall back
    # to normal live reads; never cache a failed read as an empty result.
    staging = cache.with_name(f"{cache.name}.tmp{os.getpid()}")
    try:
        staging.write_text(json.dumps(envelope))
        staging.replace(cache)
    except (OSError, ValueError, TypeError):
        try:
            staging.unlink(missing_ok=True)
        except OSError:
            pass
