"""Roster-pass telemetry: fetch counting, fail-soft recording, latest read (#273)."""

from __future__ import annotations

import json
import sys
import types
from pathlib import Path
from typing import Any

import factory_roster_cache as roster_cache


def _fake_heal(monkeypatch: Any, *, fail: bool = False) -> dict[str, Any]:
    """Install a fake factory_self_heal capturing recorded entries."""
    captured: dict[str, Any] = {"entries": []}
    module = types.ModuleType("factory_self_heal")

    def event(
        *, kind: str, pr: int, head: str, ref: str, text: str, **detail: Any
    ) -> dict[str, Any]:
        return {
            "event_type": "factory_self_heal",
            "kind": kind,
            "pr": pr,
            "head": head,
            "ref": ref,
            "text": text,
            **detail,
        }

    class LedgerStore:
        def __init__(self, repo: str) -> None:
            self.repo = repo

        def record(self, entries: list[dict[str, Any]]) -> int:
            if fail:
                raise RuntimeError("store unavailable")
            captured["entries"].extend(entries)
            return len(entries)

    module.event = event  # type: ignore[attr-defined]
    module.LedgerStore = LedgerStore  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "factory_self_heal", module)
    return captured


def test_load_counts_only_actual_fetches_per_source(tmp_path: Path, monkeypatch: Any) -> None:
    """Cache hits do not count; each miss counts once for its source."""
    roster_cache.reset_fetch_counts()
    cache = tmp_path / "cache.json"
    monkeypatch.setenv("FACTORY_ROSTER_LOOP_CACHE", str(cache))
    fetches = {"n": 0}

    def fetch() -> dict[str, list[Any]]:
        fetches["n"] += 1
        return {"runs": [], "parks": []}

    def valid(payload: Any) -> bool:
        return isinstance(payload, dict)

    roster_cache.load("FACTORY_ROSTER_LOOP_CACHE", "acme/widgets", 1000.0, fetch, valid=valid)
    roster_cache.load("FACTORY_ROSTER_LOOP_CACHE", "acme/widgets", 1001.0, fetch, valid=valid)
    assert fetches["n"] == 1
    assert roster_cache.fetch_counts() == {"loop": 1}
    roster_cache.reset_fetch_counts()


def test_flush_and_aggregate_across_processes(tmp_path: Path, monkeypatch: Any) -> None:
    """Each process appends one JSON line; aggregation sums per source."""
    roster_cache.reset_fetch_counts()
    telemetry = tmp_path / "telemetry.jsonl"
    monkeypatch.setenv("FACTORY_ROSTER_TELEMETRY_FILE", str(telemetry))
    roster_cache._count_fetch("FACTORY_ROSTER_LOOP_CACHE")
    roster_cache._count_fetch("FACTORY_ROSTER_LOOP_CACHE")
    roster_cache.flush_fetch_counts()
    roster_cache.reset_fetch_counts()
    roster_cache._count_fetch("FACTORY_ROSTER_METRICS_CACHE")
    roster_cache.flush_fetch_counts()
    assert roster_cache.aggregate_telemetry_file(telemetry) == {"loop": 2, "metrics": 1}
    roster_cache.reset_fetch_counts()


def test_record_pass_writes_one_event_with_duration_and_reads(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """record_pass aggregates file + in-process counts into one store event."""
    roster_cache.reset_fetch_counts()
    telemetry = tmp_path / "telemetry.jsonl"
    telemetry.write_text(json.dumps({"counts": {"loop": 2}}) + "\n", encoding="utf-8")
    monkeypatch.setenv("FACTORY_ROSTER_TELEMETRY_FILE", str(telemetry))
    roster_cache._count_fetch("FACTORY_ROSTER_EXCLUSIONS_CACHE")
    captured = _fake_heal(monkeypatch)
    assert roster_cache.record_pass("acme/widgets", 191.0, now=1000.0) is True
    entry = captured["entries"][0]
    assert entry["kind"] == "roster_pass"
    assert entry["duration_seconds"] == 191
    assert entry["reads"] == {"exclusions": 1, "loop": 2}
    roster_cache.reset_fetch_counts()


def test_record_pass_failure_is_swallowed(tmp_path: Path, monkeypatch: Any) -> None:
    """A store failure returns False and never raises into the pass."""
    roster_cache.reset_fetch_counts()
    _fake_heal(monkeypatch, fail=True)
    assert roster_cache.record_pass("acme/widgets", 5.0, tmp_path / "absent.jsonl") is False
    roster_cache.reset_fetch_counts()


def test_latest_roster_pass_parses_detail_and_disabled_store(
    monkeypatch: Any,
) -> None:
    """latest_roster_pass reads the newest event; disabled store reads None."""
    import factory_turso_loops as loops

    core = types.ModuleType("factory_turso_core")
    detail = {"kind": "roster_pass", "duration_seconds": 42, "reads": {"loop": 1}}
    row = {"created_at": 1700000000, "detail": json.dumps(detail)}

    class _Store:
        def read(self, _sql: str, _params: dict[str, Any]) -> list[dict[str, Any]]:
            return [row]

    core.enabled = lambda: True  # type: ignore[attr-defined]
    core.store = lambda: _Store()  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "factory_turso_core", core)
    latest = loops.latest_roster_pass("acme/widgets")
    assert latest == {"at": 1700000000, "duration_seconds": 42, "reads": {"loop": 1}}

    core.enabled = lambda: False  # type: ignore[attr-defined]
    assert loops.latest_roster_pass("acme/widgets") is None
