"""One handout must not ask GitHub once per worker whether that worker is busy."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".github" / "scripts"))

import factory_work_lease_reconcile as leases  # noqa: E402


def _ctx(calls: list[list[str]], live: list[str]) -> SimpleNamespace:
    def gh_json(args: list[str]) -> list[list[dict[str, object]]]:
        calls.append(args)
        return [
            [{"labels": [{"name": "factory:7"}, {"name": "factory:review"}]}],
            [{"labels": [{"name": "factory:12"}]}, {"labels": []}],
        ]

    def one(worker: str) -> bool:
        live.append(worker)
        return False

    return SimpleNamespace(REPO="o/r", gh_json=gh_json, worker_has_active_lease=one)


def test_many_workers_share_one_listing() -> None:
    calls: list[list[str]] = []
    live: list[str] = []
    ctx = _ctx(calls, live)
    with leases.shared_busy_read():
        busy = [
            worker for worker in map(str, range(6, 300)) if leases.worker_looks_busy(ctx, worker)
        ]
    assert busy == ["7", "12"]
    assert len(calls) == 1
    assert live == []


def test_outside_a_handout_the_check_stays_live_and_fresh() -> None:
    calls: list[list[str]] = []
    live: list[str] = []
    ctx = _ctx(calls, live)
    with leases.shared_busy_read():
        leases.worker_looks_busy(ctx, "7")
    assert leases.worker_looks_busy(ctx, "7") is False
    assert live == ["7"]
    with leases.shared_busy_read():
        leases.worker_looks_busy(ctx, "7")
    assert len(calls) == 2
