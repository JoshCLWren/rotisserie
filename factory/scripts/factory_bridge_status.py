#!/usr/bin/env python3
"""Passive bridge loaded-version telemetry and stale-tab alert evaluation.

The bridge status snapshot carries the source text actually running in each
tab (or a precomputed loaded hash derived from it). This module compares that
loaded identity with the deployed bridge source on disk and derives tick age
from timestamps already present in the snapshot. No probe is sent to a tab.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

TICK_STALE_SECONDS = 300
TICK_STALE_LABEL = "5 minutes"


def _text(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text or None


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def parse_instant(value: object) -> datetime | None:
    """Parse a timezone-aware timestamp into UTC."""
    text = _text(value)
    if text is None:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo else None


def code_hash(source_text: str) -> str:
    """SHA-256 identity of bridge source text actually loaded in a tab."""
    return hashlib.sha256(source_text.encode("utf-8")).hexdigest()


def code_version(source_text: str) -> str:
    """Short human-readable version derived from loaded source text."""
    return code_hash(source_text)[:12]


def loaded_code_identity(source_text: object = None, loaded_hash: object = None) -> dict[str, str | None]:
    """Return loaded hash/version, preferring the running source text."""
    text = source_text if isinstance(source_text, str) and source_text else None
    if text is not None:
        digest = code_hash(text)
        return {"hash": digest, "version": code_version(text), "source": "running_source"}
    digest = _text(loaded_hash)
    if digest is not None:
        return {"hash": digest, "version": digest[:12], "source": "reported_hash"}
    return {"hash": None, "version": None, "source": "missing"}


def build_bridge_snapshot_row(
    *,
    name: str,
    loaded_source: str | None = None,
    loaded_hash: str | None = None,
    last_tick_at: str | None = None,
    tick_age_seconds: float | None = None,
    deployed_path: str | None = None,
    deployed_hash: str | None = None,
) -> dict[str, Any]:
    """Build one bridge status snapshot row carrying derived loaded identity.

    This is the in-repo publisher/builder path: callers that produce a bridge
    status snapshot (the running bridge tab or its status writer) should build
    rows through this function so the reader receives loadedHash/loadedVersion
    derived from the code actually running, not a hand-written fixture shape.
    """
    identity = loaded_code_identity(loaded_source, loaded_hash)
    row: dict[str, Any] = {
        "name": name,
        "loadedHash": identity["hash"],
        "loadedVersion": identity["version"],
        "loadedSource": loaded_source,
    }
    if last_tick_at is not None:
        row["lastTickAt"] = last_tick_at
    if tick_age_seconds is not None:
        row["tickAgeSeconds"] = tick_age_seconds
    if deployed_path is not None:
        row["deployedPath"] = deployed_path
    if deployed_hash is not None:
        row["deployedHash"] = deployed_hash
    return row


def build_bridge_snapshot(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Build a bridge status snapshot document from published rows."""
    return {"bridge_tabs": rows}


def deployed_code_hash(path: str | Path | None) -> str | None:
    """Hash the deployed bridge source on disk, or None when unavailable."""
    if path is None:
        return None
    try:
        return code_hash(Path(path).read_text(encoding="utf-8"))
    except OSError:
        return None


def _first(row: dict[str, Any], *keys: str) -> object:
    for key in keys:
        if key in row:
            return row[key]
    return None


def tick_age_seconds(row: dict[str, Any], now: datetime) -> float | None:
    """Derive tick age from snapshot data already available.

    A measured age carried by the snapshot is used as-is. Otherwise age is
    computed from the last-tick timestamp against the observation time.
    """
    measured = _number(_first(row, "tickAgeSeconds", "tick_age_seconds"))
    if measured is not None:
        return max(0.0, measured)
    last_tick = parse_instant(_first(row, "lastTickAt", "last_tick_at", "lastTick", "last_tick"))
    if last_tick is None:
        return None
    return max(0.0, (now - last_tick).total_seconds())


def evaluate_bridge_alerts(
    *,
    loaded_hash: str | None,
    deployed_hash: str | None,
    age_seconds: float | None,
    stale_after_seconds: int = TICK_STALE_SECONDS,
) -> list[str]:
    """Return alert reasons. Unknown/missing signals alert, never look healthy."""
    alerts: list[str] = []
    if age_seconds is None:
        alerts.append("tick age unknown")
    elif age_seconds > stale_after_seconds:
        alerts.append(f"tick stale ({int(age_seconds)}s > {stale_after_seconds}s)")
    if not loaded_hash:
        alerts.append("loaded hash missing")
    if not deployed_hash:
        alerts.append("deployed hash missing")
    if loaded_hash and deployed_hash and loaded_hash != deployed_hash:
        alerts.append("loaded hash does not match deployed hash")
    return alerts


def _bridge_name(row: dict[str, Any], index: int) -> str:
    return _text(_first(row, "name", "bridge", "tab", "id")) or f"bridge-{index + 1}"


def summarize_bridge(
    row: dict[str, Any],
    *,
    now: datetime,
    deployed_hash: str | None,
    deployed_path: str | None = None,
    index: int = 0,
    stale_after_seconds: int = TICK_STALE_SECONDS,
) -> dict[str, Any]:
    """Build one passive bridge status summary with alert evaluation."""
    identity = loaded_code_identity(
        _first(row, "loadedSource", "loaded_source", "sourceText", "source_text"),
        _first(row, "loadedHash", "loaded_hash", "loadedCodeHash", "loaded_code_hash"),
    )
    explicit_deployed_path = deployed_path
    row_deployed_hash = _text(_first(row, "deployedHash", "deployed_hash", "deployedCodeHash"))
    row_deployed_path = explicit_deployed_path or _text(
        _first(row, "deployedPath", "deployed_path", "deployedSourcePath", "deployed_source_path")
    )
    configured_unreadable = explicit_deployed_path is not None and deployed_hash is None
    effective_deployed_hash = deployed_hash
    if not configured_unreadable:
        if effective_deployed_hash is None:
            effective_deployed_hash = row_deployed_hash
        if effective_deployed_hash is None and row_deployed_path:
            effective_deployed_hash = deployed_code_hash(row_deployed_path)
    age = tick_age_seconds(row, now)
    alerts = evaluate_bridge_alerts(
        loaded_hash=identity["hash"],
        deployed_hash=effective_deployed_hash,
        age_seconds=age,
        stale_after_seconds=stale_after_seconds,
    )
    if configured_unreadable:
        alerts = ["configured deployed source unreadable", *alerts]
    return {
        "name": _bridge_name(row, index),
        "loaded_hash": identity["hash"],
        "loaded_version": identity["version"],
        "loaded_source": identity["source"],
        "deployed_hash": effective_deployed_hash,
        "deployed_path": row_deployed_path,
        "tick_age_seconds": age,
        "stale_after_seconds": stale_after_seconds,
        "alerts": alerts,
        "status": "ALERT" if alerts else "OK",
    }


def bridge_rows(snapshot: object) -> list[dict[str, Any]]:
    """Extract bridge rows from a snapshot without probing any tab."""
    if isinstance(snapshot, list):
        return [row for row in snapshot if isinstance(row, dict)]
    if not isinstance(snapshot, dict):
        return []
    for key in ("bridge_tabs", "bridgeTabs", "bridges", "bridge_status", "bridgeStatus"):
        value = snapshot.get(key)
        if isinstance(value, list):
            return [row for row in value if isinstance(row, dict)]
        if isinstance(value, dict):
            rows = value.get("tabs") or value.get("bridges")
            if isinstance(rows, list):
                return [row for row in rows if isinstance(row, dict)]
    return []


def load_bridge_status(path: str | Path) -> object:
    """Load a bridge status snapshot JSON file."""
    return json.loads(Path(path).read_text(encoding="utf-8"))


def summarize_bridges(
    snapshot: object,
    *,
    now: datetime,
    deployed_source: str | Path | None = None,
    stale_after_seconds: int = TICK_STALE_SECONDS,
) -> list[dict[str, Any]]:
    """Summarize every bridge in a snapshot against one deployed source."""
    deployed = deployed_code_hash(deployed_source)
    deployed_path = str(deployed_source) if deployed_source is not None else None
    return [
        summarize_bridge(
            row,
            now=now,
            deployed_hash=deployed,
            deployed_path=deployed_path,
            index=index,
            stale_after_seconds=stale_after_seconds,
        )
        for index, row in enumerate(bridge_rows(snapshot))
    ]


def _age_label(age_seconds: float | None) -> str:
    if age_seconds is None:
        return "unknown"
    whole = int(age_seconds)
    if whole < 60:
        return f"{whole}s"
    minutes, seconds = divmod(whole, 60)
    return f"{minutes}m{seconds:02d}s"


def _short_hash(value: str | None) -> str:
    if not value:
        return "missing"
    return value[:12]


def render_bridge_summary(summary: dict[str, Any]) -> str:
    """Render one bridge line for status/watchdog output."""
    alerts = summary.get("alerts") or []
    alert_text = "; ".join(alerts) if alerts else "none"
    return (
        f"{summary['status']}: {summary['name']} "
        f"loaded={_short_hash(summary.get('loaded_hash'))} "
        f"deployed={_short_hash(summary.get('deployed_hash'))} "
        f"tick_age={_age_label(summary.get('tick_age_seconds'))} "
        f"alerts={alert_text}"
    )


def render_alert_lines(summaries: list[dict[str, Any]]) -> list[str]:
    """Render visible ALERT lines for every alerting bridge."""
    lines: list[str] = []
    for summary in summaries:
        for alert in summary.get("alerts") or []:
            lines.append(f"ALERT: {summary['name']}: {alert}")
    return lines


def overall_status(summaries: list[dict[str, Any]], *, missing_snapshot: bool = False) -> str:
    """Overall bridge health label."""
    if missing_snapshot:
        return "BRIDGE ALERT"
    if not summaries:
        return "NO BRIDGE TABS"
    if any(summary.get("alerts") for summary in summaries):
        return "BRIDGE ALERT"
    return "BRIDGE OK"


def render_bridge_report(
    summaries: list[dict[str, Any]],
    *,
    missing_snapshot: bool = False,
    stale_after_seconds: int = TICK_STALE_SECONDS,
) -> str:
    """Render thresholds, per-bridge summaries and alert lines."""
    lines = [
        f"Bridge telemetry: {overall_status(summaries, missing_snapshot=missing_snapshot)}",
        "Thresholds: "
        f"tick stale > {stale_after_seconds}s ({TICK_STALE_LABEL}) or tick age unknown; "
        "loaded hash != deployed hash or either hash missing => ALERT",
    ]
    if missing_snapshot:
        lines.append("ALERT: bridge status snapshot unavailable")
        return "\n".join(lines)
    if not summaries:
        lines.append("NOTE: no bridge tabs found in snapshot")
        return "\n".join(lines)
    lines.extend(render_bridge_summary(summary) for summary in summaries)
    lines.extend(render_alert_lines(summaries))
    return "\n".join(lines)


def format_bridge_markdown(
    summaries: list[dict[str, Any]],
    *,
    missing_snapshot: bool = False,
    stale_after_seconds: int = TICK_STALE_SECONDS,
) -> str:
    """Render a markdown bridge section for issue comments/watchdog output."""
    header = [
        "## Bridge telemetry",
        "",
        f"- Status: **{overall_status(summaries, missing_snapshot=missing_snapshot)}**",
        "- Thresholds: tick stale > "
        f"{stale_after_seconds}s ({TICK_STALE_LABEL}) or tick age unknown; "
        "loaded hash != deployed hash or either hash missing => ALERT",
    ]
    if missing_snapshot:
        return "\n".join(header + ["- ALERT: bridge status snapshot unavailable"])
    if not summaries:
        return "\n".join(header + ["- NOTE: no bridge tabs found in snapshot"])
    lines = header + ["", "| Bridge | Loaded | Deployed | Tick age | Status | Alerts |", "| --- | --- | --- | ---: | --- | --- |"]
    for summary in summaries:
        alerts = "; ".join(summary.get("alerts") or []) or "none"
        lines.append(
            "| {name} | `{loaded}` | `{deployed}` | {age} | {status} | {alerts} |".format(
                name=summary["name"],
                loaded=_short_hash(summary.get("loaded_hash")),
                deployed=_short_hash(summary.get("deployed_hash")),
                age=_age_label(summary.get("tick_age_seconds")),
                status=summary["status"],
                alerts=alerts,
            )
        )
    alert_lines = render_alert_lines(summaries)
    if alert_lines:
        lines.extend(["", *[f"- {line}" for line in alert_lines]])
    return "\n".join(lines)
