"""Filter-then-cap roster dispatch: generous fetch, filters, per-source caps, ceiling."""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest

from tests import turso_support as support

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".github/scripts"))
CAPS = importlib.import_module("factory_dispatch_caps")
SLOTS = importlib.import_module("factory_worker_slots")

OLD_WINDOW = 36  # max_per_tick (12) * 3, the pre-filter truncation this replaces


def test_eligible_worker_beyond_old_window_offered_when_window_top_unhealthy() -> None:
    """(a) An eligible worker past the old 36-window is no longer hidden."""
    fetched = SLOTS.offer(0, {}, limit=SLOTS.OFFER_FETCH_LIMIT)
    assert len(fetched) == SLOTS.OFFER_FETCH_LIMIT
    target = fetched[100]  # beyond the old window, inside the generous fetch
    assert target not in fetched[:OLD_WINDOW]

    unhealthy_top = set(fetched[:OLD_WINDOW])
    eligible = [worker for worker in fetched if worker not in unhealthy_top]
    assert target in eligible
    assert len(eligible) == SLOTS.OFFER_FETCH_LIMIT - OLD_WINDOW
    # The old tick-sized window saw nothing at all in the same tick.
    assert [worker for worker in fetched[:OLD_WINDOW] if worker not in unhealthy_top] == []


def test_busy_source_cannot_consume_another_sources_share() -> None:
    """(b) A busy source keeps only its derived share; the idle source is not starved."""
    workers = ["101", "201", "102", "202", "103", "203", "104"]
    sources = {worker: ("busy" if worker.startswith("1") else "idle") for worker in workers}
    shares = CAPS.derived_remaining(
        {"busy": {"concurrency_limit": 2, "active": 1, "daily_limit": None, "today": 0}},
        used_today={},
        file_caps={},
    )
    assert shares["busy"] == 1  # concurrency 2 minus 1 active reservation

    kept, messages = CAPS.cap_workers(workers, sources, shares)
    assert [w for w in kept if sources[w] == "busy"] == ["101"]
    assert len(messages) == 3
    # Under the global ceiling the busy source no longer eats the idle share.
    assert [w for w in kept[:3] if sources[w] == "busy"] == ["101"]
    assert [w for w in kept[:3] if sources[w] == "idle"] == ["201", "202"]


def test_global_ceiling_still_bounds_after_per_source_caps() -> None:
    """(c) Per-source caps pace; the global ceiling still bounds the total."""
    workers = [str(1000 + index) for index in range(30)]
    sources = {worker: f"source-{index % 3}" for index, worker in enumerate(workers)}
    kept, _ = CAPS.cap_workers(workers, sources, {"source-0": 30, "source-1": 30, "source-2": 30})
    assert kept[:12] == workers[:12]  # generous shares: ceiling alone bounds
    assert len(kept[:3]) == 3


def test_hard_daily_cap_wins_over_derived_store_limit() -> None:
    """(d) cloudflare-workers-ai stays at 1/day however large the derived signals."""
    shares = CAPS.derived_remaining(
        {
            "cloudflare-workers-ai": {
                "concurrency_limit": 10,
                "active": 0,
                "daily_limit": 10,
                "today": 0,
            }
        },
        used_today={},
        file_caps={"cloudflare-workers-ai": 5},
    )
    assert shares["cloudflare-workers-ai"] == 1

    cloudflare = [slot.worker for slot in SLOTS.slots({}) if slot.source == "cloudflare-workers-ai"]
    kept, _ = CAPS.cap_workers(cloudflare[:3], SLOTS.all_identities(), shares)
    assert kept == cloudflare[:1]

    spent = CAPS.derived_remaining(None, {"cloudflare-workers-ai": 1}, None)
    assert spent["cloudflare-workers-ai"] == 0


def test_meta_checked_in_concurrency_default_is_eight() -> None:
    """Meta budgets eight concurrent Ember workers until an operator row says otherwise."""
    shares = CAPS.derived_remaining(None, {}, {})
    assert shares["meta"] == 8

    meta_workers = [slot.worker for slot in SLOTS.slots() if slot.source == "meta"]
    kept, messages = CAPS.cap_workers(meta_workers, SLOTS.all_identities(), shares)
    assert kept == meta_workers[:8]
    assert len(messages) == len(meta_workers) - 8

    # An operator concurrency_limit row is the tunable knob and overrides
    # the checked-in default in both directions.
    raised = CAPS.derived_remaining(
        {"meta": {"concurrency_limit": 20, "active": 4, "daily_limit": None, "today": 0}},
        {}, {},
    )
    assert raised["meta"] == 16
    lowered = CAPS.derived_remaining(
        {"meta": {"concurrency_limit": 3, "active": 1, "daily_limit": None, "today": 0}},
        {}, {},
    )
    assert lowered["meta"] == 2


def test_derived_share_is_the_minimum_of_available_signals() -> None:
    shares = CAPS.derived_remaining(
        {"nvidia": {"concurrency_limit": 8, "active": 1, "daily_limit": 3, "today": 2}},
        used_today={"nvidia": 2},
        file_caps={"nvidia": 6},
    )
    # min(concurrency 8-1, store daily 3-2, file daily 6-2) = 1
    assert shares["nvidia"] == 1


def test_entry_cap_help_reads_as_ceiling_not_target() -> None:
    settings = importlib.import_module("factory_settings")
    entry = settings.BY_NAME["FACTORY_ENTRY_CAP"]
    assert "ceiling" in entry.title
    assert "not a target" in entry.description


@pytest.mark.parametrize(
    ("raw", "detail"),
    [
        ("", "empty input"),
        ("StoreUnavailable: libSQL request lost (TimeoutError)", "Expecting value"),
        ('{"workers": ["101"]}', "got dict"),
    ],
)
def test_bad_stdin_is_a_typed_error_not_a_json_crash(
    raw: str,
    detail: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An upstream stage that died without printing an array fails one cycle cleanly."""
    import io

    with pytest.raises(CAPS.DispatchInputError, match=detail):
        CAPS.parse_workers(raw)
        CAPS.parse_workers(raw)

    monkeypatch.setattr(sys, "stdin", io.StringIO(raw))
    assert CAPS.main(["filter"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "expected a JSON worker array" in captured.err
    assert "Traceback" not in captured.err


@pytest.fixture(params=support.kinds())
def store_env(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    with support.bound(request.param, tmp_path / "state.sqlite", monkeypatch) as (db, repo):
        yield db, repo, support


def test_offer_phase_share_is_advisory_batch_revalidates(store_env) -> None:
    """Caps pace the unlocked offer; the atomic claim batch still admits or refuses."""
    db, repo, support = store_env
    leases = importlib.import_module("factory_turso_leases")
    operations = importlib.import_module("factory_turso_operations")
    first, second, third = support.workers_by_source()["nvidia"][:3]
    target = 8100

    db.batch(
        [
            (
                "INSERT INTO factory_provider_budget (repo, source, concurrency_limit, updated_at)"
                " VALUES (:r, 'nvidia', 2, unixepoch())",
                {"r": repo},
            )
        ]
    )
    stale = CAPS.derived_remaining(operations.budget_usage(db, repo), {}, {})
    assert stale["nvidia"] == 2  # snapshot before any claim this tick

    assert leases.acquire_lease(repo, first, [target])
    live = CAPS.derived_remaining(operations.budget_usage(db, repo), {}, {})
    assert live["nvidia"] == 1  # busy source share shrinks; it cannot eat the global slots
    kept, _ = CAPS.cap_workers([second, third], SLOTS.all_identities(), live)
    assert kept == [second]

    # The stale share is never trusted at admission: the batch re-validates.
    assert leases.acquire_lease(repo, second, [target + 1])
    assert leases.acquire_lease(repo, third, [target + 2]) is None


def test_meta_checked_in_default_caps_claims_atomically_without_a_row(store_env) -> None:
    """No operator row: the eighth Meta claim wins, the ninth is refused in-batch."""
    db, repo, support = store_env
    leases = importlib.import_module("factory_turso_leases")
    workers = support.workers_by_source()["meta"][:9]
    tokens = [
        leases.acquire_lease(repo, worker, [8300 + index])
        for index, worker in enumerate(workers)
    ]
    assert sum(bool(token) for token in tokens) == 8
    assert tokens[-1] is None
    active = db.read(
        "SELECT count(*) AS n FROM factory_provider_reservation"
        " WHERE repo = :r AND source = 'meta'",
        {"r": repo},
    )[0]["n"]
    assert active == 8


def test_meta_operator_row_overrides_the_atomic_default_upward(store_env) -> None:
    """An operator concurrency_limit row replaces the checked-in 8 in the guard."""
    db, repo, support = store_env
    leases = importlib.import_module("factory_turso_leases")
    db.batch(
        [
            (
                "INSERT INTO factory_provider_budget (repo, source, concurrency_limit, updated_at)"
                " VALUES (:r, 'meta', 10, unixepoch())",
                {"r": repo},
            )
        ]
    )
    workers = support.workers_by_source()["meta"][:10]
    tokens = [
        leases.acquire_lease(repo, worker, [8400 + index])
        for index, worker in enumerate(workers)
    ]
    assert all(tokens)


def test_meta_operator_row_overrides_the_atomic_default_downward(store_env) -> None:
    """The same operator row can also lower Meta below the checked-in 8."""
    db, repo, support = store_env
    leases = importlib.import_module("factory_turso_leases")
    db.batch(
        [
            (
                "INSERT INTO factory_provider_budget (repo, source, concurrency_limit, updated_at)"
                " VALUES (:r, 'meta', 2, unixepoch())",
                {"r": repo},
            )
        ]
    )
    workers = support.workers_by_source()["meta"][:3]
    tokens = [
        leases.acquire_lease(repo, worker, [8500 + index])
        for index, worker in enumerate(workers)
    ]
    assert sum(bool(token) for token in tokens) == 2
    assert tokens[-1] is None
