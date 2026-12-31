"""Local systemd unit and store schema health checks for the factory watchdog."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

FACTORY_ROOT = Path(__file__).resolve().parents[1]

LOCAL_ALWAYS_ACTIVE = (
    "factory-store-sqld.service",
    "factory-store-proxy.service",
    "factory-github-webhook.service",
)
LOCAL_ONESHOT_UNITS = (
    "factory-store-backup.service",
    "factory-store-turso.service",
    "factory-github-catchup.service",
    "coordinator-ask.service",
    "coordinator-handout.service",
    "coordinator-tick.service",
    "rotisserie-factory-watchdog.service",
    "rotisserie-update.service",
    "rotisserie-labels.service",
)
LOCAL_HEALTH_UNITS = (*LOCAL_ALWAYS_ACTIVE, *LOCAL_ONESHOT_UNITS)


def local_service_problems(
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    units: Sequence[str] = LOCAL_HEALTH_UNITS,
) -> list[str]:
    """Inspect local systemd user units, not only GitHub Actions heartbeats."""
    problems: list[str] = []
    for unit in units:
        try:
            result = runner(
                [
                    "systemctl", "--user", "show", unit,
                    "-p", "LoadState", "-p", "ActiveState", "-p", "Result", "-p", "SubState",
                ],
                capture_output=True, text=True, timeout=20,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return [f"cannot read local systemd unit {unit}: {exc}"]
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()[:200]
            problems.append(f"local systemd unit {unit} unavailable: {detail or result.returncode}")
            continue
        fields = dict(
            line.split("=", 1) for line in (result.stdout or "").splitlines()
            if "=" in line
        )
        load = fields.get("LoadState", "")
        active = fields.get("ActiveState", "")
        outcome = fields.get("Result", "")
        if load != "loaded":
            problems.append(f"local unit {unit} is {load or 'unknown'} not loaded")
        elif outcome == "failed" or active == "failed":
            problems.append(f"local unit {unit} failed (Result={outcome or 'unknown'})")
        elif unit in LOCAL_ALWAYS_ACTIVE and active != "active":
            problems.append(f"local service {unit} is {active or 'unknown'}, expected active")
        elif unit in LOCAL_ONESHOT_UNITS and outcome not in {"success", ""}:
            problems.append(f"local unit {unit} last result is {outcome}")
    return problems


def schema_problems(
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> list[str]:
    """Read the store schema status; missing columns and schema/sync failures surface here."""
    script = FACTORY_ROOT / ".github" / "scripts" / "factory_turso_schema.py"
    try:
        result = runner(
            [sys.executable, str(script), "status"],
            capture_output=True, text=True, timeout=30,
            env={**os.environ, "FACTORY_STATE_SQLITE": os.environ.get("FACTORY_STATE_SQLITE", "")},
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return [f"cannot read factory store schema: {exc}"]
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()[:240]
        return [f"factory store schema status failed: {detail or result.returncode}"]
    try:
        report = json.loads(result.stdout or "{}")
    except ValueError:
        return ["factory store schema status returned invalid JSON"]
    status = str(report.get("status") or "unknown")
    if status not in {"ok", "not_configured"}:
        reasons = "; ".join(str(reason) for reason in report.get("reasons") or [])
        return [f"factory store schema is {status}: {reasons or 'no reason recorded'}"]
    return []
