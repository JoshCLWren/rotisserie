#!/usr/bin/env python3
"""Weight an `auto` pick inside the eligible live-catalog set by track record.

Data: trusted worker outcomes over seven days. When this process can
read the factory store (lease-first: a SQLite env or a live Turso token
file), records come from the store at decision time and the published
snapshot never decides; an unreadable consulted store fails closed
(``TrackRecordUnavailable``). Only a process that cannot read the store
(the run job's advisory pick, whose token file is already removed)
falls back to the published ``factory-stats.json`` named by
``FACTORY_TRACK_RECORD_FILE``, and pick reasons then name its age.

Rule, per provider, over the models that are already eligible:

* A trial is a completed or failed run. Idle runs and non-model failures
  (control plane, capacity, runner environment) are not trials.
* Success is a delivered PR for ``implement`` and a completed run for every
  other action. Each model is judged on its runs of the same action kind
  when it has ``MIN_TRIALS`` of them there, else on all its runs.
* Models with fewer than ``MIN_TRIALS`` trials, or with no success yet, are
  untried. ``EXPLORE_SHARE`` of picks go to them by per-tick rotation over
  the sorted untried set, so new catalog models get tried and none starves.
* A model with ``PROVEN_BAD_TRIALS`` or more trials and a success rate under
  ``PROVEN_BAD_RATE`` is proven bad and is skipped for that action. The rule
  is absolute: a provider with few models does not lift a bad one. So is a
  model with ``NEVER_RAN_TRIALS`` or more trials, no completed run in the window
  and only failures in ``NEVER_RAN_FAILURES``: it never started a coding session
  (NVIDIA lists translation, PII and small chat models beside coding ones; each
  burned 3-6 runs a week before the ten-trial rule caught it). When every
  eligible model is proven bad, the pick fails so the caller moves on to
  another provider. An owner-pinned provider (``REQUESTED_PROVIDER``) keeps
  every model, because the owner asked for that provider.
* The other picks are Thompson sampling over the tried models: Beta posteriors
  around the fleet-wide success rate (every provider, same action), with
  evidence capped at ``EVIDENCE_CAP`` trials. The win probabilities are capped
  at ``MAX_SHARE`` so concurrent workers spread; the pick's cycle position
  rotates per dispatch tick and phase-shifts per worker (see ``pick``), so
  concurrent workers spread instead of stacking. Shares are floored and
  quantized to integer cycle slots (at least one per tried model when they
  fit), so a fixed worker waits at most ``ceil(len(tried) / weighted_positions)
  * ROTATION_CYCLE`` ticks for each tried model; a hot model (``hot``) may take
  up to ``HOT_MAX_SHARE``: about 68% of all picks while untried models exist
  (0.8 x 0.85), 85% when none do, and the other tried models keep at least 15%.
* Hot: ``HOT_MIN_TRIALS`` or more trials, and the Wilson lower bound of the
  success rate (90% one sided) at least ``HOT_LIFT`` times the fleet rate and
  at least ``HOT_FLOOR``. The cooldown policy (factory_track_record_cooldown)
  uses the same test. Each value reads ``FACTORY_HOT_*`` from the environment.
* With no tried model, the pick rotates uniformly over the sorted eligible
  set: index ``(tick + worker) % count``. The rotation position is named in
  the reason, so tick fairness is observable in the selection log, not
  implicit hash luck. The hash seed in :func:`shares` only stabilizes the
  Thompson share estimate (the same for every worker); it never orders a
  pick.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import random
import re
import sys
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from factory_track_record_store import (  # noqa: F401  (re-exported for callers/tests)
    FILE_ENV,
    KIND_ENV,
    TrackRecordUnavailable,
    records_with_source,
    snapshot_age_seconds,
)

WINDOW = "7d"
MIN_TRIALS = 3
EXPLORE_SHARE = 0.2
MAX_SHARE = 0.7
HOT_MAX_SHARE = 0.85
HOT_MIN_TRIALS = 10
HOT_LIFT = 1.5
HOT_FLOOR = 0.15
HOT_Z = 1.2816
PRIOR_TRIALS = 2.0
EVIDENCE_CAP = 50
PROVEN_BAD_TRIALS = 10
PROVEN_BAD_RATE = 0.05
# Actions whose lanes are thin and expensive get a reachable breaker. Repair
# attempts spread across many models never reach ten trials each, so no model is
# ever proven bad and the fleet keeps retrying models that cannot do the work.
PROVEN_BAD_TRIALS_BY_BASIS = {"ci-repair": 3, "merge-conflict": 3}
NEVER_RAN_TRIALS = 4
NEVER_RAN_FAILURES = frozenset({"unknown_failure", "model_unavailable"})
DRAWS = 400
# Per-tick rotation cycle for explore/weighted picks. One cycle position per
# (tick, worker): consecutive ticks step one position; consecutive workers
# phase-shift by WORKER_PHASE_STRIDE, coprime to the cycle, so they spread
# across it instead of clumping in one segment.
ROTATION_CYCLE = 1000
WORKER_PHASE_STRIDE = 37
# Smallest tried share: one weighted-segment cycle position.
MIN_TRIED_SHARE = 1.0 / ((1.0 - EXPLORE_SHARE) * ROTATION_CYCLE)
MAX_AGE_SECONDS = 2 * 24 * 3600
NON_MODEL_FAILURES = frozenset(
    {"control_plane_failure", "no_capacity", "environment_failure", "worker_environment_failure"}
)
DELIVERY_KINDS = frozenset({"implement"})
PINNED_ENV = "REQUESTED_PROVIDER"
MERGE_CONFLICT = "factory:merge-conflict"
KIND_RE = re.compile(r"[a-z-]{0,40}")
SELECTION_LINE = re.compile(r"\[factory-model-selection\] (\{.*\})\s*$", re.M)


class NoUsableModelError(ValueError):
    """Every eligible model of the provider is proven bad for this action."""


@dataclass(frozen=True)
class Record:
    successes: int
    trials: int
    basis: str
    # Trials over every action when none of them ever started a session, else 0.
    never_ran: int = 0

    @property
    def proven_bad(self) -> bool:
        if self.never_ran >= NEVER_RAN_TRIALS:
            return True
        trials = PROVEN_BAD_TRIALS_BY_BASIS.get(self.basis, PROVEN_BAD_TRIALS)
        return self.trials >= trials and self.successes < PROVEN_BAD_RATE * self.trials


def setting(name: str, default: float) -> float:
    """``FACTORY_<name>`` from the environment when it is a non-negative number."""
    try:
        value = float(os.environ.get(f"FACTORY_{name}", ""))
    except ValueError:
        return default
    return value if math.isfinite(value) and value >= 0 else default


def wilson_floor(record: Record) -> float:
    if record.trials <= 0:
        return 0.0
    z, n = HOT_Z, record.trials
    p = record.successes / n
    middle = p + z * z / (2 * n)
    spread = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return max(0.0, (middle - spread) / (1 + z * z / n))


def hot(record: Record | None, fleet_rate: float) -> bool:
    """Enough trials and a success rate clearly above the fleet's."""
    if record is None or record.trials < setting("HOT_MIN_TRIALS", HOT_MIN_TRIALS):
        return False
    bar = max(setting("HOT_FLOOR", HOT_FLOOR), setting("HOT_LIFT", HOT_LIFT) * fleet_rate)
    return wilson_floor(record) >= bar


def action_kind(assignment: Mapping[str, Any], labels: Collection[str] = ()) -> str:
    """The action a dispatched assignment asks for, named as the planner names it.

    The assignment stage never names a conflict, so the PR's labels decide that.
    """
    if assignment.get("kind") == "issue":
        return "split" if assignment.get("action") == "split" else "implement"
    if assignment.get("kind") != "pr":
        return ""
    from factory_work_policy_backlog import completion_action_for

    stage = str(assignment.get("stage") or "")
    conflicted = MERGE_CONFLICT in labels or stage == MERGE_CONFLICT
    return completion_action_for(stage, conflicted) or "pr"


def _trial(window: Mapping[str, Any], kind: str) -> tuple[int, int]:
    def number(key: str) -> int:
        value = window.get(key)
        return value if isinstance(value, int) and value > 0 else 0

    failures = window.get("failures")
    ignored = (
        sum(v for k, v in failures.items() if k in NON_MODEL_FAILURES and isinstance(v, int))
        if isinstance(failures, Mapping)
        else 0
    )
    trials = number("completed") + max(number("failed") - ignored, 0)
    success = number("delivered") if kind in DELIVERY_KINDS else number("completed")
    return min(success, trials), trials


def _never_ran(window: Mapping[str, Any]) -> int:
    """All-action trials when none completed and every failure preceded the model run."""
    failures = window.get("failures")
    if window.get("completed") or not isinstance(failures, Mapping):
        return 0
    counted = {
        k: v
        for k, v in failures.items()
        if k not in NON_MODEL_FAILURES and isinstance(v, int) and v > 0
    }
    return sum(counted.values()) if counted and set(counted) <= NEVER_RAN_FAILURES else 0


def _fresh(stats: Mapping[str, Any], now: datetime) -> bool:
    stamp = stats.get("counts_generated_at") or stats.get("generated_at")
    if not isinstance(stamp, str):
        return False
    try:
        when = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return False
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return 0 <= (now - when).total_seconds() <= MAX_AGE_SECONDS


def parse(stats: object, kind: str, now: datetime) -> dict[tuple[str, str], Record]:
    """Per (source, model) record from a published stats snapshot; empty when stale."""
    if not isinstance(stats, Mapping) or not _fresh(stats, now):
        return {}
    rows = stats.get("models")
    found: dict[tuple[str, str], Record] = {}
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, Mapping):
            continue
        source, model = row.get("source"), row.get("model")
        windows = row.get("windows")
        window = windows.get(WINDOW) if isinstance(windows, Mapping) else None
        if (
            not isinstance(source, str)
            or not isinstance(model, str)
            or not isinstance(window, Mapping)
        ):
            continue
        never_ran = _never_ran(window)
        kinds = window.get("kinds")
        same = kinds.get(kind) if kind and isinstance(kinds, Mapping) else None
        if isinstance(same, Mapping):
            successes, trials = _trial(same, kind)
            if trials >= MIN_TRIALS:
                found[(source, model)] = Record(successes, trials, kind, never_ran)
                continue
        successes, trials = _trial(window, kind)
        if trials:
            found[(source, model)] = Record(successes, trials, "all", never_ran)
    return found


def records(kind: str | None = None, *, repo: str | None = None) -> dict[tuple[str, str], Record]:
    """Records for ``kind`` (default: this job's action kind), store-first."""
    found, _source = records_with_source(kind, repo, parse)
    return found


def has_history(source: str, models: Sequence[str]) -> bool:
    found = records()
    return any(
        (record := found.get((source, model))) is not None and record.trials >= MIN_TRIALS
        for model in models
    )


def proven_bad(source: str, models: Sequence[str]) -> set[str]:
    found = records()
    return {
        model for model in models if (r := found.get((source, model))) is not None and r.proven_bad
    }


def fleet_prior(found: Mapping[tuple[str, str], Record]) -> float:
    tried = [r for r in found.values() if r.trials >= MIN_TRIALS]
    return (sum(r.successes for r in tried) + 1) / (sum(r.trials for r in tried) + 2)


def proven(source: str, models: Sequence[str]) -> set[str]:
    """Models with enough trials and at least one success."""
    found = records()
    return {
        model
        for model in models
        if (record := found.get((source, model))) is not None
        and record.trials >= MIN_TRIALS
        and record.successes > 0
    }


def best(kind: str, skip: Collection[str] = ()) -> tuple[str, str, str] | None:
    """The proven model with the strongest record for ``kind``: (source, model, why).

    Deterministic, unlike ``pick``: the highest Wilson floor among models with
    ``MIN_TRIALS`` trials, a success, and no proven-bad record, outside the
    ``skip`` sources. None without one.
    """
    found, origin = records_with_source(kind, None, parse)
    ranked = sorted(
        (
            (-wilson_floor(record), -record.successes, source, model, record)
            for (source, model), record in found.items()
            if record.trials >= MIN_TRIALS and record.successes > 0 and not record.proven_bad
            and source not in skip
        ),
        key=lambda row: row[:4],
    )
    if not ranked:
        return None
    floor, _, source, model, record = ranked[0]
    age = f"; snapshot age {snapshot_age_seconds()}s" if origin == "snapshot" else ""
    return source, model, (
        f"track record: {record.successes} of {record.trials} {record.basis} runs succeeded"
        f" in {WINDOW}; success floor {-floor:.2f}{age}"
    )


def _score(record: Record, prior: float) -> tuple[float, float]:
    scale = min(1.0, EVIDENCE_CAP / record.trials)
    alpha = prior * PRIOR_TRIALS + record.successes * scale
    beta = (1 - prior) * PRIOR_TRIALS + (record.trials - record.successes) * scale
    return alpha, beta


def shares(source: str, tried: dict[str, Record], prior: float | None = None) -> dict[str, float]:
    """Thompson win probabilities, capped and floored per model; same for every worker."""
    names = sorted(tried)
    if prior is None:
        prior = fleet_prior({(source, name): record for name, record in tried.items()})
    params = [_score(tried[name], prior) for name in names]
    # Estimation only: a stable seed makes the share estimate reproducible.
    # It never orders a pick; pick() rotates over these shares by tick.
    seed = hashlib.sha256(f"{source}:{','.join(names)}".encode()).digest()
    rng = random.Random(int.from_bytes(seed[:8], "big"))
    wins = dict.fromkeys(names, 0)
    for _ in range(DRAWS):
        draws = [rng.betavariate(a, b) for a, b in params]
        wins[names[draws.index(max(draws))]] += 1
    result = {name: wins[name] / DRAWS for name in names}
    if len(names) < 2:
        return result
    top = setting("HOT_MAX_SHARE", HOT_MAX_SHARE)
    cap = {n: max(MAX_SHARE, min(top, 1.0)) if hot(tried[n], prior) else MAX_SHARE for n in names}
    from factory_weighted_rotation import capped_shares
    return capped_shares(result, cap, MIN_TRIED_SHARE)


def pick(
    source: str, models: Sequence[str], rotation: int = 0, worker: str = ""
) -> tuple[str, str]:
    """One model from ``models`` and why, rotated by dispatch tick.

    ``rotation`` is the existing dispatch/run sequence (the caller's
    ``GITHUB_RUN_ID``); ``worker`` spreads concurrent slots in the same
    tick. The eligible set is ordered by sorted model id, and every branch
    rotates over it deterministically: uniform and explore picks visit
    every member before any repeats; weighted picks give every tried model
    a cycle slot (rotating when tried outnumber weighted positions), so a
    fixed worker waits at most ``max_gap_bound(len(tried), weighted_positions,
    ROTATION_CYCLE)`` ticks (first pick and max gap; weighted positions are
    ``ROTATION_CYCLE`` minus explore positions spent). Same tick, worker
    and set always make the same pick. No hash decides it.
    """
    if not models:
        raise ValueError("no eligible models")
    ordered = sorted(set(models))
    found, origin = records_with_source(None, None, parse)
    age_note = f"; snapshot age {snapshot_age_seconds()}s" if origin == "snapshot" else ""
    bad = [m for m in ordered if (r := found.get((source, m))) is not None and r.proven_bad]
    if bad and os.environ.get(PINNED_ENV, "auto") == source:
        bad = []
    eligible = ordered
    if bad:
        eligible = [m for m in ordered if m not in bad]
        if not eligible:
            raise NoUsableModelError(
                f"every eligible {source} model is proven bad: {PROVEN_BAD_TRIALS}+ trials and "
                f"under {PROVEN_BAD_RATE:.0%} success in {WINDOW}"
            )
    skipped = f"skipped {len(bad)} proven-bad; " if bad else ""
    tick = int(rotation)
    worker_text = str(worker)
    if worker_text and not worker_text.isdecimal():
        raise ValueError(f"invalid worker {worker!r}: expected empty or a numeric slot ID")
    worker_value = int(worker_text) if worker_text.isdecimal() else 0
    position = (tick + WORKER_PHASE_STRIDE * worker_value) % ROTATION_CYCLE
    sampled = {
        m: r
        for m in eligible
        if (r := found.get((source, m))) is not None and r.trials >= MIN_TRIALS
    }
    tried = {m: r for m, r in sampled.items() if r.successes > 0}
    if not tried:
        index = (tick + worker_value) % len(eligible)
        need = "a success" if sampled else f"{MIN_TRIALS}+ trials"
        return eligible[index], (
            f"{skipped}uniform: no eligible {source} model has {need} in {WINDOW}; "
            f"rotation {index + 1}/{len(eligible)} at tick {tick}{age_note}"
        )
    untried = [m for m in eligible if m not in tried]
    # MAX_SHARE caps one model's pick share so concurrent workers spread.
    # Apply it even when only one model has a track record; otherwise a single
    # proven model takes every slot and rate-limits itself.
    explore = EXPLORE_SHARE
    if untried and len(tried) == 1:
        explore = min(1.0, max(EXPLORE_SHARE, 1.0 - setting("MAX_SHARE", MAX_SHARE)))
    spent_positions = int(round(explore * ROTATION_CYCLE)) if untried else 0
    if untried and position < spent_positions:
        index = (tick + worker_value) % len(untried)
        model = untried[index]
        record = found.get((source, model))
        history = (
            f"{record.trials} trials and no success"
            if record and record.trials >= MIN_TRIALS
            else f"{record.trials if record else 0} trials (under {MIN_TRIALS})"
        )
        return model, (
            f"{skipped}explore: {history} in {WINDOW}; "
            f"{explore:.0%} of picks try models with little history; "
            f"rotation {index + 1}/{len(untried)} at tick {tick}{age_note}"
        )
    prior = fleet_prior(found)
    weights = shares(source, tried, prior)
    # Partition the cycle into integer positions: the explore segment
    # [0, spent_positions) is spent above, and each tried model owns its
    # share of the remaining positions in sorted order, at least one
    # position, so no tried model falls between integer positions.
    from factory_weighted_rotation import cycle_slots

    weighted_positions = ROTATION_CYCLE - spent_positions
    cycle_index = (tick + WORKER_PHASE_STRIDE * worker_value) // ROTATION_CYCLE
    slots = cycle_slots(weights, weighted_positions, cycle_index)
    remaining = position - spent_positions
    chosen = sorted(tried)[-1]
    for name in sorted(tried):
        remaining -= slots[name]
        if remaining < 0:
            chosen = name
            break
    record = tried[chosen]
    return chosen, (
        f"{skipped}track record: {record.successes} of {record.trials} {record.basis} runs "
        f"succeeded in {WINDOW}; score {record.successes / record.trials:.2f}; "
        f"pick share {weights[chosen]:.4g}{'; hot' if hot(record, prior) else ''}; "
        f"cycle slots {slots[chosen]}/{weighted_positions}; "
        f"rotation tick {tick}, cycle position {position}/{ROTATION_CYCLE}{age_note}"
    )


def logged_selection(log: str) -> dict[str, str]:
    """Kind and reason from the first selection marker, which precedes any model output."""
    match = SELECTION_LINE.search(log)
    try:
        found = json.loads(match.group(1)) if match else None
    except ValueError:
        found = None
    if not isinstance(found, dict):
        return {"kind": "", "reason": ""}
    kind = str(found.get("kind") or "")
    picked = f"{found.get('source') or '?'} / {found.get('model') or '?'}"
    return {
        "kind": kind if KIND_RE.fullmatch(kind) else "",
        "reason": f"{picked}: {found.get('reason') or ''}"[:300],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("kind", "marker"))
    parser.add_argument("--log", type=Path)
    parser.add_argument("--labels-json", default="[]")
    args = parser.parse_args(argv)
    if args.command == "marker":
        if args.log is None:
            parser.error("marker needs --log")
        log = args.log.read_text(encoding="utf-8", errors="replace")
        print(json.dumps(logged_selection(log)))
        return 0
    try:
        assignment = json.loads(os.environ.get("FACTORY_ASSIGNMENT") or "{}")
        labels = json.loads(args.labels_json)
    except ValueError:
        assignment, labels = {}, []
    if not isinstance(assignment, dict):
        assignment = {}
    names = [x for x in labels if isinstance(x, str)] if isinstance(labels, list) else []
    print(action_kind(assignment, names))
    return 0


if __name__ == "__main__":
    with __import__("contextlib").suppress(ImportError):
        __import__("factory_crash").install()
    sys.exit(main())
