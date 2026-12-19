"""Trusted-store coverage for the additive reliability timing projection."""

from __future__ import annotations

import importlib
from pathlib import Path

import pytest

from tests import turso_support as support

exports = importlib.import_module("factory_turso_exports")


@pytest.mark.parametrize("kind", support.kinds())
def test_reliability_exports_measured_attempt_times(
    kind: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with support.bound(kind, tmp_path / "state.sqlite", monkeypatch) as (db, repo):
        def event(
            event_type: str, event_id: str, run_id: str, *,
            source: str = "provider-a", duration: object = None,
            stage: str = "review", target_repo: str = repo,
            origin: str = "github-actions",
        ) -> tuple[str, dict[str, object]]:
            return support.core.event_insert(
                target_repo,
                origin,
                event_type,
                {
                    "event_id": event_id, "run_id": run_id, "worker": "42",
                    "source": source, "model": "shared-model",
                    "action_kind": stage, "duration_ms": duration,
                    "failure_log_tail": "must never be exported",
                },
                subject_type="worker",
                subject_number=42,
            )

        db.batch([
            event("worker_completed", "runtime:1", "1"),
            event("model_attempt", "attempt:1", "1", duration=1000),
            event("model_attempt", "attempt:2", "1", duration=0),
            event("model_attempt", "attempt:3", "1"),
            event("model_attempt", "attempt:4", "1", duration=4000, source="provider-b"),
            event("worker_failed", "runtime:2", "2", stage="ci-repair"),
            event("model_attempt", "attempt:5", "2", duration=-1),
            event("model_attempt", "attempt:6", "2", duration="999"),
            event("model_attempt", "attempt:7", "3", duration=60),
            event("worker_completed", "runtime:3", "3", target_repo=repo + "-other"),
            event("model_attempt", "outside:1", "1", target_repo=repo + "-other"),
            event("model_attempt", "untrusted:1", "1", origin="rotisserie-external"),
            (
                "UPDATE factory_state_events SET created_at = unixepoch() - 172800"
                " WHERE event_id = 'attempt:7'",
                {},
            ),
        ])
        report = exports.export_reliability(repo)
        assert report["schema_version"] == 1
        rows = report["attempt_timings"]
        timings = {(r["window"], r["stage"], r["source"]): r for r in rows}
        assert len(rows) == len(timings) == 7
        assert timings["24h", "review", "provider-a"] == {
            "window": "24h", "stage": "review", "source": "provider-a",
            "model": "shared-model", "attempts": 3, "timed_attempts": 2,
            "unknown_duration_attempts": 1, "mean_duration_ms": 500.0,
        }
        assert timings["24h", "review", "provider-b"]["mean_duration_ms"] == 4000.0
        repair = timings["24h", "ci-repair", "provider-a"]
        assert (repair["attempts"], repair["timed_attempts"]) == (2, 0)
        assert repair["unknown_duration_attempts"] == 2
        assert repair["mean_duration_ms"] is None
        assert timings["7d", None, "provider-a"]["mean_duration_ms"] == 60.0
        assert ("24h", None, "provider-a") not in timings
        assert report["models"][0]["windows"]["24h"]["runs"] == 2
