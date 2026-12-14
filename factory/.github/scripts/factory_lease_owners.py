"""Which Actions run owns each worker claim, and whether that run still executes.

Worker IDs name roster slots, and later runs reuse them, so a live run for a
worker does not prove that the worker's current claim is its own. The owner of
a claim is the Entry run recorded on its worker row: the dispatcher records
it in the same tick that dispatches the run (``bind_claim_run``), and the
worker re-records it at start. There is no inference from nearby runs: a
run queued long after its claim would fall outside any dispatch window, and
the claim would then sit unowned until its TTL expired.

A claim is renewed only while its recorded owner runs and is otherwise left
to expire. It is released at once only when its recorded run has completed.
A live fork repair run for the worker, dispatched after the claim, keeps the
claim, because fork runs record no run ID.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

FORK_WORKFLOW = "factory-fork-execution.yml"
LIVE_STATUSES = frozenset({"queued", "in_progress", "waiting", "requested", "pending"})
CLOCK_SKEW_SECONDS = 120
LOOKUP_LIMIT = 20
TITLE_RE = re.compile(r"\bFactory\s+(\d+)\b")

Get = Callable[[str], object]
Run = Mapping[str, Any]


class ActiveWorkerResult(tuple[set[int], set[str]]):
    """Pair of resolved workers and credible unresolved runs with set compatibility.

    ``live_runs`` keeps each live run with its resolved worker for claim ownership.
    """

    live_runs: tuple[Run, ...]
    run_workers: dict[str, str]

    def __new__(
        cls,
        workers: set[int],
        unresolved: set[str],
        live_runs: Iterable[Run] = (),
        run_workers: Mapping[str, str] | None = None,
    ) -> ActiveWorkerResult:
        result = tuple.__new__(cls, (workers, unresolved))
        result.live_runs = tuple(live_runs)
        result.run_workers = dict(run_workers or {})
        return result

    def __eq__(self, other: object) -> bool:
        if isinstance(other, set):
            return self[0] == other
        return tuple.__eq__(self, other)


def github_timestamp_epoch(value: object) -> int | None:
    """Parse one GitHub timestamp into epoch seconds when possible."""
    if not isinstance(value, str) or not value:
        return None
    try:
        return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())
    except ValueError:
        return None


@dataclass(frozen=True)
class Owner:
    claim_id: str
    worker: str
    run_id: str
    state: str  # running | completed | unknown
    recorded: bool

    def describe(self) -> str:
        if not self.run_id:
            return "no owning run found"
        how = "recorded" if self.recorded else "fork repair"
        return f"run {self.run_id} ({how}), {self.state}"


def run_worker(run: Run, workers: Mapping[str, str]) -> str:
    match = TITLE_RE.search(str(run.get("display_title") or run.get("name") or ""))
    return match.group(1) if match else workers.get(str(run.get("id") or ""), "")


def run_state(run: Run) -> str:
    status = str(run.get("status") or "").lower()
    if status in LIVE_STATUSES:
        return "running"
    return "completed" if status == "completed" else "unknown"


def worker_claims(leases: Iterable[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """Active worker rows only; target and slot rows share their worker row's claim."""
    return [
        lease
        for lease in leases
        if lease.get("active")
        and str(lease.get("key") or "").rsplit(":", 2)[-2:-1] == ["worker"]
        and str(lease.get("worker") or "").isdecimal()
        and lease.get("claim_id")
    ]


def is_fork_run(run: Run) -> bool:
    title = str(run.get("display_title") or run.get("name") or "")
    return str(run.get("path") or "").endswith(FORK_WORKFLOW) or "fork repair" in title


def _since_claim(
    lease: Mapping[str, Any], runs: Sequence[Run], workers: Mapping[str, str]
) -> list[Run]:
    """Runs for the lease's worker created after the claim; used only for fork runs."""
    acquired = github_timestamp_epoch(lease.get("acquired_at"))
    if acquired is None:
        return []
    found: list[Run] = []
    for run in runs:
        created = github_timestamp_epoch(run.get("created_at"))
        if created is None or run_worker(run, workers) != str(lease["worker"]):
            continue
        if created >= acquired - CLOCK_SKEW_SECONDS:
            found.append(run)
    return found


def owner_of(lease: Mapping[str, Any], runs: Sequence[Run], workers: Mapping[str, str]) -> Owner:
    claim, worker = str(lease["claim_id"]), str(lease["worker"])
    forks = [
        run
        for run in _since_claim(lease, runs, workers)
        if is_fork_run(run) and run_state(run) == "running"
    ]
    if forks:
        return Owner(claim, worker, str(forks[0].get("id") or ""), "running", False)
    recorded = str(lease.get("run_id") or "")
    if recorded:
        found = [run for run in runs if str(run.get("id") or "") == recorded]
        state = run_state(found[0]) if found else "unknown"
        return Owner(claim, worker, recorded, state, True)
    return Owner(claim, worker, "", "unknown", False)


def _lookup(get: Get, lease: Mapping[str, Any]) -> list[Run]:
    """Fetch the one recorded run; unrecorded claims have no owner to look up."""
    recorded = str(lease.get("run_id") or "")
    if not recorded.isdecimal():
        return []
    run = get(f"actions/runs/{recorded}")
    return [run] if isinstance(run, dict) else []


def claim_owners(
    leases: Iterable[Mapping[str, Any]],
    get: Get,
    live_runs: Iterable[Run] = (),
    workers: Mapping[str, str] | None = None,
) -> list[Owner]:
    """The owner of each active worker claim; a failed lookup leaves that owner unknown.

    Only claims with a recorded run ID resolve an owner. Unrecorded claims —
    legacy rows from before dispatch-time recording, or a dispatch whose
    same-tick recording failed — stay unknown and are left to expire at their
    TTL; they are never renewed or released on inferred evidence.
    """
    workers = dict(workers or {})
    runs = list(live_runs)
    owners: list[Owner] = []
    lookups = 0
    for lease in worker_claims(leases):
        owner = owner_of(lease, runs, workers)
        wanted = bool(lease.get("run_id"))
        if owner.state == "unknown" and wanted and lookups < LOOKUP_LIMIT:
            lookups += 1
            try:
                runs.extend(_lookup(get, lease))
            except Exception as exc:
                print(
                    f"[factory-controller] owner lookup for claim {owner.claim_id[:8]} failed"
                    f" ({type(exc).__name__}); leaving it to expire",
                    file=sys.stderr,
                )
            owner = owner_of(lease, runs, workers)
        owners.append(owner)
    return owners


def reconcile(repo: str, get: Get, active: object, ledger: Any) -> list[Owner]:
    """Renew claims whose owner runs; release claims whose recorded run completed."""
    if not ledger.enabled():
        return []
    owners = claim_owners(
        ledger.list_leases(repo),
        get,
        getattr(active, "live_runs", ()),
        getattr(active, "run_workers", {}),
    )
    running = [owner.claim_id for owner in owners if owner.state == "running"]
    if running:
        ledger.renew_owned_claims(repo, running)
    for owner in owners:
        if owner.state != "completed" or not owner.recorded:
            continue
        released = ledger.release_lease(
            repo, owner.worker, owner.claim_id, f"owning-run-{owner.run_id}-completed"
        )
        print(
            f"[factory-controller] released claim {owner.claim_id[:8]} of worker {owner.worker}:"
            f" owning run {owner.run_id} completed" + ("" if released else " (already released)"),
            file=sys.stderr,
        )
    return owners
