"""Console settings, capability inventory and doctor diagnostics."""

from __future__ import annotations

import base64
import json
import sys
from pathlib import Path

import pytest

from rotisserie import cli
from rotisserie.factory_console import runtime
from rotisserie.factory_console.github import GitHubNotFoundError, Obj

sys.path.insert(0, str(Path(__file__).resolve().parent))

from console_dispatch_support import (  # type: ignore[import-not-found]
    job,
    step,
)
from test_factory_console import (  # type: ignore[import-not-found]
    HEALTHY,
    REPO,
    START,
    WORKER,
    FakeGitHub,
    fake,
    invoke,
    live_catalog,
    stats_snapshot,
    why_routes,
)

__all__ = ["fake", "live_catalog"]


def test_settings_validate_before_writing(fake: FakeGitHub) -> None:
    code, out = invoke(["settings", "pr-wip-limit", "15"])
    assert code == 0 and "Open pull request limit set to 15" in out
    assert ["variable", "set", "FACTORY_PR_WIP_LIMIT", "--repo", REPO, "--body", "15"] in fake.calls
    code, out = invoke(["settings", "FACTORY_PR_WIP_LIMIT", "lots"])
    assert code == 2 and "whole number" in out
    code, out = invoke(["settings", "priority-order", "e2e,bogus"])
    assert code == 2 and "unknown priority" in out


def test_settings_list_comes_from_the_factory_registry(fake: FakeGitHub) -> None:
    code, out = invoke(["settings", "--json"])
    names = {row["name"] for row in json.loads(out)["settings"]}
    assert {"FACTORY_SLOTS_PER_PROVIDER", "FACTORY_PR_WIP_LIMIT", "FACTORY_PRIORITY_ORDER"} <= names
    assert code == 0


def test_providers_are_discovered_from_the_factory_runtime() -> None:
    keys = {provider.key for provider in runtime.providers()}
    sources = {str(item) for item in runtime.module("factory_worker_slots").sources()}
    assert len(keys) == len(sources)
    assert "opencode-go" in keys and "opencode-free" not in keys
    go = runtime.resolve_provider("opencode-go")
    assert go.model_prefix == "opencode-go/" and go.secrets == ("OPENCODE_GO_CLIENT_ID",)
    assert runtime.resolve_provider("openrouter-free").model_prefix == "openrouter/"


def test_graph_commands_still_require_config(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as raised:
        cli.main(["inspect"])
    assert raised.value.code == 2
    assert "--config is required" in capsys.readouterr().err


def test_factory_help_lists_commands(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        cli.main(["factory", "--help"])
    text = capsys.readouterr().out
    for command in ("run", "status", "report", "stats", "settings", "cancel", "watch"):
        assert command in text


def test_paused_models_count_as_paused_only_until_the_cooldown_ends() -> None:
    from rotisserie.factory_console.service import reliability

    past: Obj = {"status": "cooling", "cooldown_until": "2026-11-21T20:00:00Z"}
    future: Obj = {"status": "cooling", "cooldown_until": "2026-11-22T05:00:00Z"}
    assert reliability.health_status(past, START) == "healthy"
    assert reliability.health_status(future, START) == "paused"
    assert reliability.health_status({"status": "retired"}, START) == "retired"


def test_stats_does_not_show_an_expired_pause(fake: FakeGitHub) -> None:
    fake.routes["contents/factory-stats.json"] = stats_snapshot(
        (
            "opencode-free",
            "hy4-flash-free",
            5,
            1,
            {"status": "cooling", "cooldown_until": "2026-11-21T20:00:00Z"},
        ),
    )
    code, out = invoke(["stats"])
    assert code == 0
    assert "paused until" not in out


def test_status_shows_each_workers_model_from_its_run_name(fake: FakeGitHub) -> None:
    other = runtime.module("factory_worker_slots").worker_id("opencode-free", 2)
    third = runtime.module("factory_worker_slots").worker_id("opencode-free", 3)
    fake.routes[r"issues\?state=open&per_page=100&page=1&"] = [
        {"number": 11, "title": "Exact model", "labels": [{"name": f"factory:{WORKER}"}]},
        {"number": 12, "title": "Auto model", "labels": [{"name": f"factory:{other}"}]},
        {"number": 13, "title": "Old run", "labels": [{"name": f"factory:{third}"}]},
    ]
    fake.routes[r"free-model-factory-entry.yml/runs\?status=in_progress"] = {
        "workflow_runs": [
            {
                "id": 1,
                "display_title": (
                    f"Factory {WORKER} · opencode-go/hy4-flash-free · fixed-model entry"
                ),
                "status": "in_progress",
            },
            {"id": 2, "display_title": f"Factory {other} · auto · fixed-model entry"},
            {"id": 3, "display_title": f"Factory {third} · fixed-model entry"},
        ]
    }
    code, out = invoke(["status"])
    assert code == 0
    assert "Model" in out
    assert "opencode-go/hy4-flash-free" in out
    assert "auto (not yet reported)" in out
    assert "not recorded (older run)" in out
    code, out = invoke(["--json", "status"])
    models = {item["ref"]: item["model"] for item in json.loads(out)["working"]}
    assert models == {
        "issue:11": "opencode-go/hy4-flash-free",
        "issue:12": "auto (not yet reported)",
        "issue:13": "not recorded (older run)",
    }


def test_models_flags_track_record_models_the_provider_dropped(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    from rotisserie.factory_console.service import catalog

    fake.routes["contents/factory-stats.json"] = stats_snapshot(
        ("opencode-free", "hy4-flash-free", 10, 2, HEALTHY),
        ("opencode-free", "deepseek-v4.1-flash-free", 29, 4, HEALTHY),
    )
    monkeypatch.setattr(catalog, "opencode_catalog", lambda: ["opencode-go/hy4-flash-free"])
    code, out = invoke(["--json", "models", "opencode-go"])
    rows = {row["model"]: row for row in json.loads(out)["models"]}
    assert code == 0
    assert rows["opencode-go/hy4-flash-free"]["offered"] is True
    assert rows["opencode-go/deepseek-v4.1-flash-free"]["offered"] is False
    assert "no longer offered" in rows["opencode-go/deepseek-v4.1-flash-free"]["source"]


def _finished(run: int, message: str, result: str = "failed") -> object:
    from rotisserie.factory_console.service.outcomes import RequestOutcome

    return RequestOutcome(
        run, START, f"pr:{run}", "dispatched", "", "ci-repair", "m", "w", run, result,
        message, "not-met", "",
    )  # fmt: skip


def test_doctor_flags_one_gate_rejecting_most_workers() -> None:
    """The fast checks ran tests main had deleted: every Rust worker 'failed'."""
    from rotisserie.factory_console.service.doctor import systemic_rejection

    gate = (
        "Code saved; validation incomplete; factory fast checks failed: "
        "native ingress/deployment/write guard tests"
    )
    found = [_finished(n, gate) for n in range(4)] + [_finished(9, "model gave up")]
    finding = systemic_rejection(found)  # type: ignore[arg-type]
    assert finding.status == "fail"
    assert "4 of 5 recent workers were rejected by the same factory gate" in finding.text
    assert "native ingress/deployment/write guard tests" in finding.text
    healthy = systemic_rejection([_finished(1, "model gave up")])  # type: ignore[list-item]
    assert healthy.status == "ok"


def test_doctor_reports_a_missing_stats_snapshot_and_a_failed_publisher(
    fake: FakeGitHub,
) -> None:
    fake.routes["contents/factory-stats.json"] = lambda: (_ for _ in ()).throw(
        GitHubNotFoundError("missing")
    )
    fake.routes["factory-status-pages.yml/runs"] = {
        "workflow_runs": [{"id": 77, "status": "completed", "conclusion": "failure"}]
    }
    fake.routes[r"actions/runs/77/jobs"] = {
        "jobs": [
            job(
                "publish-live-dashboard",
                [step("Generate factory dashboard", conclusion="failure")],
                conclusion="failure",
                job_id=78,
            )
        ]
    }
    fake.routes[r"check-runs/78/annotations"] = [
        {"annotation_level": "failure", "message": "Process completed with exit code 1."}
    ]
    fake.texts["actions/jobs/78/logs"] = (
        "Traceback (most recent call last):\n"
        "ValueError: factory slot capacity must be a positive integer\n"
    )
    fake.routes["fixed-model-factory-dispatch.yml/runs"] = {
        "workflow_runs": [{"id": 1, "created_at": "2026-11-21T22:59:00Z"}]
    }
    why_routes(fake, [])
    code, out = invoke(["doctor"])
    assert code == 4
    assert "reliability snapshot: factory-stats.json has never been published" in out
    assert "dashboard publisher: last run failure at step 'Generate factory dashboard'" in out
    assert "factory slot capacity must be a positive integer" in out
    assert "✓ scheduler: running" in out


def test_doctor_fix_reruns_the_publisher_for_a_stale_snapshot(fake: FakeGitHub) -> None:

    stale = {"generated_at": "2026-11-21T20:00:00Z", "models": [], "providers": []}
    fake.routes["contents/factory-stats.json"] = {
        "content": base64.b64encode(json.dumps(stale).encode()).decode()
    }
    fake.routes["factory-status-pages.yml/runs"] = {
        "workflow_runs": [{"id": 77, "status": "completed", "conclusion": "success"}]
    }
    fake.routes["fixed-model-factory-dispatch.yml/runs"] = {
        "workflow_runs": [{"id": 1, "created_at": "2026-11-21T22:59:00Z"}]
    }
    why_routes(fake, [])
    code, out = invoke(["doctor"])
    assert "factory-stats.json is stale" in out
    assert "Safe repairs are available: baste doctor --fix" in out
    assert not any(call[0] == "workflow" for call in fake.calls)
    code, out = invoke(["doctor", "--fix"])
    run = next(call for call in fake.calls if call[0] == "workflow")
    assert run[:3] == ["workflow", "run", "factory-status-pages.yml"]
    assert "started factory-status-pages.yml" in out
