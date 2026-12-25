"""The candidate-health snapshot handed via env/job output stays bounded.

Regression: the full export reached 131272 bytes as FACTORY_CANDIDATE_HEALTH,
over Linux MAX_ARG_STRLEN (131072), so bash could not start the reserve
step and every assignment aborted pre-session. Only proven_models reads
that env copy, so it keeps proven rows only, under a hard byte cap. The
dashboard's full export_candidate_health shape is unchanged.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / ".github/scripts"
sys.path.insert(0, str(SCRIPTS))

from factory_model_failover import (  # noqa: E402
    CANDIDATE_HEALTH_ENV_MAX_BYTES,
    compact_candidate_health,
    proven_models,
)

MAX_ARG_STRLEN = 131072


def _encoded(snapshot: dict) -> bytes:
    return json.dumps(snapshot, sort_keys=True, separators=(",", ":")).encode()


def _row(model: str, outcome: str, status: str, updated: int) -> dict:
    return {
        "source": "nvidia", "model": model, "status": status,
        "outcome": outcome, "updated": updated, "until": updated + 3600,
        "detail": "x" * 200,
    }


def test_oversized_snapshot_compacts_under_cap_preserving_proven() -> None:
    proven = [
        _row(f"proven-{i}", outcome, "healthy", 1_700_000_000 + i)
        for i, outcome in enumerate(["success", "work_failure", "agent_timeout"] * 10)
    ]
    noise = [
        _row(f"noise-{i}", "provider_throttle", "cooling", 1_700_000_000 + i)
        for i in range(800)
    ] + [
        _row(f"retired-{i}", "success", "retired", 1_700_000_000 + i) for i in range(50)
    ]
    snapshot = {
        "models": noise + proven,
        "providers": [{"source": "nvidia", "outcome": "provider_quota",
                       "updated": 1, "until": 2, "detail": "y" * 5000}],
    }
    assert len(_encoded(snapshot)) > MAX_ARG_STRLEN

    compact = compact_candidate_health(snapshot)

    assert len(_encoded(compact)) <= CANDIDATE_HEALTH_ENV_MAX_BYTES < 100_000
    assert proven_models(json.dumps(compact)) == proven_models(json.dumps(snapshot))
    assert "providers" not in compact
    assert all(
        set(row) <= {"source", "model", "outcome", "status"} for row in compact["models"]
    )


def test_proven_rows_alone_over_cap_keep_most_recent() -> None:
    rows = [
        _row(f"model-{i:04d}-{'m' * 80}", "success", "healthy", 1_700_000_000 + i)
        for i in range(2000)
    ]
    snapshot = {"models": rows, "providers": []}
    assert len(_encoded(snapshot)) > MAX_ARG_STRLEN

    compact = compact_candidate_health(snapshot)

    assert len(_encoded(compact)) <= CANDIDATE_HEALTH_ENV_MAX_BYTES
    kept = [row["model"] for row in compact["models"]]
    assert kept[0] == rows[-1]["model"]  # most recent first
    assert rows[0]["model"] not in kept  # oldest dropped at the cap
    assert kept == [row["model"] for row in rows[-len(kept):]][::-1]


def test_compact_matches_proven_filter_and_dedupes() -> None:
    snapshot = {"models": [
        _row("a", "success", "healthy", 10),
        _row("a", "work_failure", "cooling", 20),  # newer row for same pair wins
        _row("b", "success", "unavailable", 30),
        _row("c", "no_work", "healthy", 40),
        {"source": "nvidia", "model": "d", "outcome": "agent_timeout", "updated": 50},
        {"source": "nvidia", "model": 7, "outcome": "success", "status": "healthy"},
        "not-a-row",
    ], "providers": [{"source": "nvidia"}]}
    compact = compact_candidate_health(snapshot)
    assert proven_models(json.dumps(compact)) == {("nvidia", "a"), ("nvidia", "d")}
    by_model = {row["model"]: row for row in compact["models"]}
    assert by_model["a"]["outcome"] == "work_failure"
    assert compact_candidate_health(None) == {"models": []}
    assert compact_candidate_health({"models": "nope"}) == {"models": []}


def test_validate_assignment_requests_compact_copy() -> None:
    shell = (SCRIPTS / "free-model-factory-validate-assignment.sh").read_text()
    assert "export-candidate-health --compact-for-env" in shell


def test_cli_compact_flag_prints_bounded_shape(tmp_path: Path) -> None:
    env = {**os.environ, "FACTORY_STATE_SQLITE": str(tmp_path / "state.sqlite")}
    env.pop("FACTORY_TURSO_URL", None)
    env.pop("FACTORY_DB_USAGE_FILE", None)
    result = subprocess.run(
        [sys.executable, str(SCRIPTS / "factory_state_operations.py"),
         "export-candidate-health", "--compact-for-env", "--repo", "owner/repo"],
        env=env, capture_output=True, text=True, check=False, timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"models": []}
    assert len(result.stdout.encode()) <= CANDIDATE_HEALTH_ENV_MAX_BYTES
