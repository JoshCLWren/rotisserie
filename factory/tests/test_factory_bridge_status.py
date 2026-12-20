"""Focused tests for passive bridge loaded-version telemetry and alerts."""

from __future__ import annotations

import importlib.util
import io
import json
import sys
from contextlib import redirect_stdout
from datetime import UTC, datetime
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "factory_bridge_status.py"
SPEC = importlib.util.spec_from_file_location("factory_bridge_status", SCRIPT)
assert SPEC and SPEC.loader
bridge_status = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = bridge_status
SPEC.loader.exec_module(bridge_status)

STATUS_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "factory-status.py"
STATUS_SPEC = importlib.util.spec_from_file_location("factory_status_cli_bridge", STATUS_SCRIPT)
assert STATUS_SPEC and STATUS_SPEC.loader
factory_status = importlib.util.module_from_spec(STATUS_SPEC)
sys.modules[STATUS_SPEC.name] = factory_status
STATUS_SPEC.loader.exec_module(factory_status)

WATCHDOG_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "factory_watchdog.py"
WATCHDOG_SPEC = importlib.util.spec_from_file_location("factory_watchdog_bridge", WATCHDOG_SCRIPT)
assert WATCHDOG_SPEC and WATCHDOG_SPEC.loader
watchdog = importlib.util.module_from_spec(WATCHDOG_SPEC)
sys.modules[WATCHDOG_SPEC.name] = watchdog
WATCHDOG_SPEC.loader.exec_module(watchdog)

NOW = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)


def test_loaded_identity_derived_from_running_source_text() -> None:
    source = "console.log('bridge-v1');"
    identity = bridge_status.loaded_code_identity(source)
    assert identity["hash"] == bridge_status.code_hash(source)
    assert identity["version"] == bridge_status.code_hash(source)[:12]
    assert identity["source"] == "running_source"


def test_loaded_identity_falls_back_to_reported_hash() -> None:
    identity = bridge_status.loaded_code_identity(None, "abc123def456")
    assert identity["hash"] == "abc123def456"
    assert identity["version"] == "abc123def456"[:12]
    assert identity["source"] == "reported_hash"


def test_tick_age_uses_snapshot_timestamp_or_measured_age() -> None:
    row = {"lastTickAt": "2026-12-19T11:58:00Z"}
    assert bridge_status.tick_age_seconds(row, NOW) == 120.0
    measured = {"tickAgeSeconds": 17, "lastTickAt": "2000-01-01T00:00:00Z"}
    assert bridge_status.tick_age_seconds(measured, NOW) == 17.0
    assert bridge_status.tick_age_seconds({}, NOW) is None


def test_alerts_for_stale_tick_hash_mismatch_and_missing() -> None:
    alerts = bridge_status.evaluate_bridge_alerts(
        loaded_hash="aaa",
        deployed_hash="bbb",
        age_seconds=301,
    )
    assert "tick stale (301s > 300s)" in alerts
    assert "loaded hash does not match deployed hash" in alerts

    missing = bridge_status.evaluate_bridge_alerts(
        loaded_hash=None,
        deployed_hash=None,
        age_seconds=None,
    )
    assert "tick age unknown" in missing
    assert "loaded hash missing" in missing
    assert "deployed hash missing" in missing


def test_healthy_bridge_has_no_alerts() -> None:
    digest = bridge_status.code_hash("same")
    alerts = bridge_status.evaluate_bridge_alerts(
        loaded_hash=digest,
        deployed_hash=digest,
        age_seconds=30,
    )
    assert alerts == []


def test_summarize_bridge_reports_loaded_vs_deployed_hash_passively(tmp_path: Path) -> None:
    deployed = tmp_path / "bridge.js"
    deployed.write_text("console.log('deployed');\n", encoding="utf-8")
    row = {
        "name": "buffy",
        "loadedSource": "console.log('stale');\n",
        "lastTickAt": "2026-12-19T11:59:30Z",
        "loaderTs": None,
    }
    summary = bridge_status.summarize_bridge(
        row,
        now=NOW,
        deployed_hash=bridge_status.deployed_code_hash(deployed),
        deployed_path=str(deployed),
    )
    assert summary["name"] == "buffy"
    assert summary["loaded_hash"] == bridge_status.code_hash("console.log('stale');\n")
    assert summary["deployed_hash"] == bridge_status.code_hash("console.log('deployed');\n")
    assert summary["tick_age_seconds"] == 30.0
    assert summary["status"] == "ALERT"
    assert "loaded hash does not match deployed hash" in summary["alerts"]


def test_unknown_tick_age_alerts_even_when_hashes_match() -> None:
    digest = bridge_status.code_hash("ok")
    summary = bridge_status.summarize_bridge(
        {"name": "dot", "loadedHash": digest, "loaderTs": None},
        now=NOW,
        deployed_hash=digest,
        deployed_path="/tmp/bridge.js",
    )
    assert summary["status"] == "ALERT"
    assert summary["tick_age_seconds"] is None
    assert "tick age unknown" in summary["alerts"]


def test_bridge_rows_accepts_snapshot_shapes() -> None:
    row = {"name": "buffy"}
    assert bridge_status.bridge_rows({"bridge_tabs": [row]}) == [row]
    assert bridge_status.bridge_rows({"bridges": [row]}) == [row]
    assert bridge_status.bridge_rows([row]) == [row]
    assert bridge_status.bridge_rows({"nope": []}) == []


def test_render_bridge_report_shows_thresholds_and_alert_lines(tmp_path: Path) -> None:
    deployed = tmp_path / "bridge.js"
    deployed.write_text("new", encoding="utf-8")
    snapshot = {
        "bridge_tabs": [
            {
                "name": "buffy",
                "loadedSource": "old",
                "lastTickAt": "2026-12-19T11:00:00Z",
            }
        ]
    }
    summaries = bridge_status.summarize_bridges(snapshot, now=NOW, deployed_source=deployed)
    report = bridge_status.render_bridge_report(summaries)
    assert "Bridge telemetry: BRIDGE ALERT" in report
    assert "tick stale > 300s (5 minutes) or tick age unknown" in report
    assert "loaded hash != deployed hash or either hash missing => ALERT" in report
    assert "ALERT: buffy:" in report
    assert "loaded=" in report
    assert "deployed=" in report


def test_factory_status_render_prefixes_verdict_and_shows_bridge_alerts() -> None:
    data = {
        "repo": "org/repo",
        "minutes": 60,
        "now": NOW.isoformat(),
        "verdict": "NO RECENT FACTORY DELIVERY PROVEN",
        "active_entries": [],
        "queued_entries": [],
        "ended_entries": [],
        "failed_entries": [],
        "successful_entries": [],
        "long_running": [],
        "dispatches": [],
        "last_dispatch": None,
        "opened": [],
        "merged": [],
        "model_opened": [],
        "model_merged": [],
        "bot_opened": [],
        "bot_merged": [],
        "dispatch_capped": False,
        "main_ci": None,
        "snapshot_freshness": "CURRENT",
        "snapshot_age": "1m ago",
        "snapshot_error": None,
        "pr_window_limited": False,
    }
    summaries = [
        {
            "name": "buffy",
            "loaded_hash": "a" * 64,
            "loaded_version": "a" * 12,
            "deployed_hash": "b" * 64,
            "tick_age_seconds": 400,
            "status": "ALERT",
            "alerts": ["tick stale (400s > 300s)", "loaded hash does not match deployed hash"],
        }
    ]
    rendered = factory_status.render(data, bridge_summaries=summaries)
    assert "VERDICT: BRIDGE ALERT | NO RECENT FACTORY DELIVERY PROVEN" in rendered
    assert "ALERT: buffy: tick stale (400s > 300s)" in rendered
    assert "ALERT: buffy: loaded hash does not match deployed hash" in rendered
    assert "Thresholds:" in rendered


def test_factory_status_loads_bridge_snapshot_file(tmp_path: Path) -> None:
    deployed = tmp_path / "bridge.js"
    deployed.write_text("deployed", encoding="utf-8")
    snapshot = {
        "bridges": [
            {"name": "dot", "loadedSource": "deployed", "lastTickAt": "2026-12-19T11:59:50Z"}
        ]
    }
    status_path = tmp_path / "bridge-status.json"
    status_path.write_text(json.dumps(snapshot), encoding="utf-8")
    args = type(
        "Args",
        (),
        {"bridge_status": str(status_path), "deployed_source": str(deployed)},
    )()
    summaries, missing = factory_status._bridge_status_from_args(args, None, NOW)
    assert missing is False
    assert summaries is not None
    assert summaries[0]["status"] == "OK"
    assert summaries[0]["alerts"] == []


def test_builder_publishes_loaded_identity_through_real_snapshot_path(tmp_path: Path) -> None:
    deployed = tmp_path / "bridge.js"
    deployed.write_text("console.log('deployed');\n", encoding="utf-8")
    running_source = "console.log('deployed');\n"
    row = bridge_status.build_bridge_snapshot_row(
        name="buffy",
        loaded_source=running_source,
        last_tick_at="2026-12-19T11:59:30Z",
        deployed_path=str(deployed),
    )
    snapshot = bridge_status.build_bridge_snapshot([row])
    # Persist/load through the same snapshot file path the reader consumes.
    status_path = tmp_path / "bridge-status.json"
    status_path.write_text(json.dumps(snapshot), encoding="utf-8")
    loaded_snapshot = bridge_status.load_bridge_status(status_path)
    summaries = bridge_status.summarize_bridges(
        loaded_snapshot,
        now=NOW,
        deployed_source=deployed,
    )
    assert len(summaries) == 1
    summary = summaries[0]
    assert summary["name"] == "buffy"
    assert summary["loaded_hash"] == bridge_status.code_hash(running_source)
    assert summary["loaded_version"] == bridge_status.code_version(running_source)
    assert summary["deployed_hash"] == bridge_status.deployed_code_hash(deployed)
    assert summary["status"] == "OK"
    assert summary["alerts"] == []


def test_unreadable_configured_deployed_reference_alerts_even_if_row_hash_matches(
    tmp_path: Path,
) -> None:
    missing = tmp_path / "missing-bridge.js"
    running_source = "console.log('same');\n"
    digest = bridge_status.code_hash(running_source)
    row = bridge_status.build_bridge_snapshot_row(
        name="buffy",
        loaded_source=running_source,
        last_tick_at="2026-12-19T11:59:30Z",
        deployed_hash=digest,  # row claims match
    )
    snapshot = bridge_status.build_bridge_snapshot([row])
    summaries = bridge_status.summarize_bridges(
        snapshot,
        now=NOW,
        deployed_source=missing,  # explicitly configured but unreadable
    )
    assert len(summaries) == 1
    summary = summaries[0]
    assert summary["status"] == "ALERT"
    assert "configured deployed source unreadable" in summary["alerts"]
    # Must not fall back to row hash and look healthy.
    assert summary["deployed_hash"] is None
    assert "loaded hash != deployed hash" not in " ".join(summary["alerts"])


def test_watchdog_prints_bridge_status_every_round(tmp_path: Path, monkeypatch) -> None:
    deployed = tmp_path / "bridge.js"
    deployed.write_text("deployed", encoding="utf-8")
    snapshot = {
        "bridge_tabs": [
            {"name": "buffy", "loadedSource": "old", "lastTickAt": "2026-12-19T11:00:00Z"}
        ]
    }
    status_path = tmp_path / "bridge-status.json"
    status_path.write_text(json.dumps(snapshot), encoding="utf-8")
    monkeypatch.setattr(watchdog, "fetch_runs", lambda repo: [])
    monkeypatch.setattr(
        watchdog, "heartbeat", lambda runs, now, stale: watchdog.Heartbeat("stale", 9999, "Fixed Model Factory Dispatcher")
    )
    out = io.StringIO()
    with redirect_stdout(out):
        rc = watchdog.main(
            [
                "--repo",
                "org/repo",
                "--bridge-status",
                str(status_path),
                "--deployed-source",
                str(deployed),
                "--lock-file",
                str(tmp_path / "watchdog.lock"),
                "--dry-run",
            ]
        )
    text = out.getvalue()
    assert rc == 0
    assert "Bridge telemetry: BRIDGE ALERT" in text
    assert "ALERT: buffy:" in text
    assert "Thresholds:" in text
    assert "dry run: would retry the roster dispatch" in text
