"""Scripted dispatch jobs and scheduler responses for console tests."""

from __future__ import annotations

import json
import sys
from datetime import timedelta
from pathlib import Path

from rotisserie.factory_console.github import JSON, Obj

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_factory_console import (  # type: ignore[import-not-found]
    START,
    WORKER,
    FakeGitHub,
)


def step(name: str, status: str = "completed", conclusion: str = "success", at: int = 0) -> Obj:
    stamp = (START + timedelta(seconds=at)).isoformat().replace("+00:00", "Z")
    return {
        "name": name,
        "status": status,
        "conclusion": conclusion if status == "completed" else None,
        "started_at": stamp,
        "completed_at": stamp,
    }


def job(
    name: str,
    steps: list[Obj],
    status: str = "completed",
    conclusion: str = "success",
    job_id: int = 1,
) -> Obj:
    listed: list[JSON] = list(steps)
    return {
        "id": job_id,
        "name": name,
        "status": status,
        "conclusion": conclusion if status == "completed" else None,
        "steps": listed,
        "started_at": "2026-11-21T23:00:10Z",
        "completed_at": "2026-11-21T23:01:00Z",
    }


DISPATCH_DONE = [
    job(
        "dispatch",
        [
            step("Set up job"),
            step("Capture scheduling inventory once"),
            step("Advance selected issue or pull request, or pick next work for a model"),
            step(
                "Report quota-deferred targeted dispatch without failing a worker",
                conclusion="skipped",
            ),
        ],
        job_id=11,
    )
]


def dispatched_log(**overrides: object) -> str:
    result = {
        "status": "dispatched",
        "kind": "issue",
        "number": 3953,
        "action": "implement",
        "worker": WORKER,
        "provider": "opencode-free",
        "model": "opencode-go/hy4-flash-free",
        "forced": True,
        "slot_index": None,
        "dispatched_at": int(START.timestamp()),
    }
    result.update(overrides)
    return "dispatch\tAdvance\t2026-11-21T23:00:30Z " + json.dumps(result) + "\n"


def scheduler_routes(
    fake: FakeGitHub, *, log: str, jobs: list[Obj] | None = None, worker: list[Obj] | None = None
) -> None:
    fake.routes["actions/runs/900/jobs"] = {"jobs": list[JSON](jobs or DISPATCH_DONE)}
    fake.routes["actions/runs/900$"] = {
        "id": 900,
        "status": "completed",
        "conclusion": "success",
        "created_at": "2026-11-21T23:00:00Z",
    }
    fake.texts["actions/jobs/11/logs"] = log
    fake.routes["issues/3953$"] = {
        "number": 3953,
        "title": "New releases: Fix missing publisher and volume titles",
        "labels": [],
        "state": "open",
    }
    fake.routes["free-model-factory-entry.yml/runs"] = {
        "workflow_runs": [
            {
                "id": 950,
                "display_title": f"Factory {WORKER} · fixed-model entry",
                "created_at": "2026-11-21T23:00:31Z",
                "status": "in_progress",
            }
        ]
    }
    fake.routes["actions/runs/950/jobs"] = {
        "jobs": list[JSON](
            worker
            or [
                job(
                    "run / Validate assignment under worker lock (trusted)",
                    [step("Verify original active claim and live target")],
                    job_id=21,
                ),
                job(
                    "run / factory",
                    [
                        step("Select execution candidate at dispatch time"),
                        step(
                            "Run continuous fixed-model factory session",
                            status="in_progress",
                            at=60,
                        ),
                    ],
                    status="in_progress",
                    job_id=22,
                ),
            ]
        )
    }
    fake.routes["actions/runs/950$"] = {
        "id": 950,
        "status": "in_progress",
        "created_at": "2026-11-21T23:00:31Z",
        "run_started_at": "2026-11-21T23:00:35Z",
    }
