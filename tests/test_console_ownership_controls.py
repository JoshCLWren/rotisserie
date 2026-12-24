"""Takeover, lease release, and revocation behavior."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import cast

import pytest

from rotisserie.factory_console import runtime
from rotisserie.factory_console.github import JSON

sys.path.insert(0, str(Path(__file__).resolve().parent))

from console_dispatch_support import (  # type: ignore[import-not-found]
    dispatched_log,
    scheduler_routes,
)
from test_factory_console import (  # type: ignore[import-not-found]
    WORKER,
    FakeClock,
    FakeGitHub,
    fake,
    invoke,
    live_catalog,
    sync_rows,
)

__all__ = ["fake", "live_catalog"]


def test_take_over_stops_the_holder_first(fake: FakeGitHub) -> None:
    holder = runtime.module("factory_worker_slots").worker_id("z-ai", 0)
    released = {"done": False}

    def issue() -> JSON:
        labels: list[JSON] = [] if released["done"] else [{"name": f"factory:{holder}"}]
        return {"number": 3953, "title": "t", "labels": labels, "state": "open"}

    scheduler_routes(fake, log=dispatched_log())
    fake.routes["issues/3953$"] = issue
    fake.routes = {
        "status=in_progress": {
            "workflow_runs": [
                {
                    "id": 777,
                    "display_title": f"Factory {holder} · fixed-model entry",
                    "status": "in_progress",
                    "run_started_at": "2026-11-21T22:00:00Z",
                }
            ]
        },
        **fake.routes,
    }
    clock = FakeClock()

    def release(count: int) -> None:
        released["done"] = True

    clock.on_sleep = release
    code, out = invoke(
        ["run", "opencode-go", "auto", "--target", "issue:3953", "--take-over", "--no-wait"],
        clock=clock,
    )
    assert code == 0, out
    cancel = [call for call in fake.calls if call[:2] == ["run", "cancel"]]
    assert cancel and cancel[0][2] == "777"
    workflow = next(index for index, call in enumerate(fake.calls) if call[0] == "workflow")
    assert fake.calls.index(cancel[0]) < workflow
    assert fake.dispatch_inputs()["force_slot"] == "true"
    assert "#3953 is free" in out


def test_take_over_removes_an_outside_agents_claim_first(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    from rotisserie.factory_console.service import external

    claim = "11111111-1111-4111-8111-111111111111"
    revoked: list[dict[str, str]] = []
    monkeypatch.setattr(
        external,
        "holder",
        lambda github, number: (
            None if revoked else {"claim_id": claim, "client": "codebuff-phone", "actor": "josh"}
        ),
    )

    def revoke(github: object, **kwargs: str) -> dict[str, object]:
        revoked.append(kwargs)
        return {"status": "revoked", "claim_id": kwargs["claim_id"]}

    monkeypatch.setattr(external, "revoke", revoke)
    scheduler_routes(fake, log=dispatched_log())
    fake.routes["issues/3953$"] = {"number": 3953, "title": "t", "labels": [], "state": "open"}
    code, out = invoke(
        [
            "--json",
            "run",
            "opencode-go",
            "auto",
            "--target",
            "issue:3953",
            "--take-over",
            "--no-wait",
        ],
    )
    assert code == 0, out
    assert revoked and revoked[0]["claim_id"] == claim
    assert revoked[0]["reason"] == "operator take-over of #3953"
    assert json.loads(out)["revoked_external_claim"]["claim_id"] == claim
    assert fake.dispatch_inputs()["force_slot"] == "true"


def test_take_over_stops_when_the_outside_claim_cannot_be_removed(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    from rotisserie.factory_console.service import external

    monkeypatch.setattr(
        external,
        "holder",
        lambda github, number: {
            "claim_id": "11111111-1111-4111-8111-111111111111",
            "client": "codebuff-phone",
            "actor": "josh",
        },
    )
    monkeypatch.setattr(
        external, "revoke", lambda github, **kwargs: {"status": "conflict", "reason": "stale_claim"}
    )
    scheduler_routes(fake, log=dispatched_log())
    fake.routes["issues/3953$"] = {"number": 3953, "title": "t", "labels": [], "state": "open"}
    code, out = invoke(
        ["run", "opencode-go", "auto", "--target", "issue:3953", "--take-over", "--no-wait"]
    )
    assert code != 0
    assert "stale_claim" in out
    assert not any(call[0] == "workflow" for call in fake.calls)


def test_take_over_without_neon_explains_and_continues(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    from rotisserie.factory_console.service import external

    def unavailable(github: object, number: int) -> None:
        raise external.ClaimStoreUnavailable("FACTORY_TURSO_URL is not set")

    monkeypatch.setattr(external, "holder", unavailable)
    scheduler_routes(fake, log=dispatched_log())
    fake.routes["issues/3953$"] = {"number": 3953, "title": "t", "labels": [], "state": "open"}
    code, out = invoke(
        ["run", "opencode-go", "auto", "--target", "issue:3953", "--take-over", "--no-wait"]
    )
    assert code == 0, out
    assert "baste revoke" in out


def test_take_over_retries_when_a_routine_pass_reclaims_the_item(fake: FakeGitHub) -> None:
    """Stopping the holder frees the item; a routine pass can grab it first."""
    slots = runtime.module("factory_worker_slots")
    first, second = str(slots.worker_id("z-ai", 0)), str(slots.worker_id("kilo-auto", 0))
    phase = {"n": 0}  # 0: first holds it, 1: second re-claimed it, 2: free

    def issue() -> JSON:
        owner = {0: first, 1: second}.get(phase["n"])
        labels: list[JSON] = [{"name": f"factory:{owner}"}] if owner else []
        return {"number": 3953, "title": "t", "labels": labels, "state": "open"}

    def running() -> JSON:
        owner = {0: first, 1: second}.get(phase["n"])
        rows: list[JSON] = []
        if owner:
            rows.append(
                {
                    "id": 777 + phase["n"],
                    "display_title": f"Factory {owner} · fixed-model entry",
                    "status": "in_progress",
                    "run_started_at": "2026-11-21T22:00:00Z",
                }
            )
        return {"workflow_runs": rows}

    def decision() -> str:
        sent = sum(1 for call in fake.calls if call[0] == "workflow")
        if sent == 1:
            return (
                '{"status":"busy","number":3953,"owner":"factory:'
                + second
                + '","owner_worker":"'
                + second
                + '"}\n'
            )
        return cast(str, dispatched_log())

    scheduler_routes(fake, log="")
    fake.texts["actions/jobs/11/logs"] = decision
    fake.routes["issues/3953$"] = issue
    fake.routes = {"status=in_progress": running, **fake.routes}
    clock = FakeClock()

    def release(count: int) -> None:
        cancels = sum(1 for call in fake.calls if call[:2] == ["run", "cancel"])
        phase["n"] = 1 if cancels == 1 else 2

    clock.on_sleep = release
    code, out = invoke(
        ["--json", "run", "opencode-go", "auto", "--target", "issue:3953", "--take-over",
         "--no-wait"],
        clock=clock,
    )  # fmt: skip
    data = json.loads(out)
    assert code == 0, out
    assert data["take_over_attempts"] == 2
    assert data["stopped_workers"] == [first, second]
    cancels = [call[2] for call in fake.calls if call[:2] == ["run", "cancel"]]
    assert cancels == ["777", "778"]
    assert sum(1 for call in fake.calls if call[0] == "workflow") == 2


def test_leases_without_neon_explains_and_shows_owner_labels(fake: FakeGitHub) -> None:
    fake.routes["pr-list"] = sync_rows((301, "factory:unowned"), (305, f"factory:{WORKER}"))
    code, out = invoke(["--json", "leases"])
    data = json.loads(out)
    assert code == 0 and data["source"] == "labels"
    assert "visible only to the trusted factory runtime" in data["note"]
    assert [row["target"] for row in data["rows"]] == ["#305"]
    code, out = invoke(["--json", "leases", "pr:301"])
    assert json.loads(out)["rows"] == [
        {"target": "#301", "holder": "free", "active": False, "expires_at": "", "owner_run": ""}
    ]


def test_leases_release_expired_needs_neon(fake: FakeGitHub) -> None:
    code, out = invoke(["leases", "--release-expired"])
    assert code == 3 and "Cannot release leases" in out


def test_leases_read_neon_when_configured(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    import types

    from rotisserie.factory_console.service import sync as branch_sync

    def list_leases(repo: str) -> list[dict[str, object]]:
        return [
            {"key": f"factory-lease-v1:{repo}:worker:43", "worker": "43", "claim_id": "abc",
             "active": True, "expires_at": "2026-11-22T13:00:00+00:00"},
            {"key": f"factory-lease-v1:{repo}:target:301", "operation": "scheduler-9",
             "claim_id": "def", "active": False, "expires_at": "2026-11-22T11:00:00+00:00"},
        ]  # fmt: skip

    ledger = types.SimpleNamespace(list_leases=list_leases)
    monkeypatch.setattr(branch_sync, "load_ledger", lambda env=None: (ledger, ""))
    code, out = invoke(["--json", "leases"])
    data = json.loads(out)
    assert data["source"] == "neon"
    assert [(r["target"], r["active"]) for r in data["rows"]] == [
        ("worker:43", True),
        ("#301", False),
    ]
    assert data["rows"][1]["holder"].startswith("operation scheduler-9")


def test_revoke_command_removes_an_external_claim(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    from rotisserie.factory_console.service import external

    seen: list[dict[str, object]] = []

    def revoke(github: object, **kwargs: object) -> dict[str, object]:
        seen.append(kwargs)
        return {"status": "revoked", "claim_id": kwargs["claim_id"]}

    monkeypatch.setattr(external, "revoke", revoke)
    claim = "11111111-1111-4111-8111-111111111111"
    code, out = invoke(["--json", "revoke", claim, "--reason", "phone went offline"])
    assert code == 0, out
    assert json.loads(out)["status"] == "revoked"
    assert seen[0]["claim_id"] == claim and seen[0]["reason"] == "phone went offline"


def test_revoke_command_reports_a_refusal(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    from rotisserie.factory_console.service import external

    def revoke(github: object, **kwargs: object) -> dict[str, object]:
        raise ValueError("GitHub actor lacks verified write access to this repository")

    monkeypatch.setattr(external, "revoke", revoke)
    code, out = invoke(["revoke", "11111111-1111-4111-8111-111111111111", "--reason", "x"])
    assert code == 4
    assert "write access" in out


def test_claim_store_failure_is_a_redacted_json_hold(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    from rotisserie.factory_console.service import external

    def reserve(github: object, **kwargs: object) -> dict[str, object]:
        raise ConnectionRefusedError("postgresql://role:secret@host/db refused")

    monkeypatch.setattr(external, "reserve_next", reserve)
    code, out = invoke(["--json", "reserve-next", "--client", "chatgpt"])
    assert code == 4
    data = json.loads(out)
    assert data["status"] == "held"
    assert data["retry"] == "check_lease_before_retry"
    assert "ConnectionRefusedError" in data["reason"]
    assert "secret" not in out
