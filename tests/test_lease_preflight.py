"""Lease preflight verdicts: a lane starts only on the store's explicit answer.

Empty owner labels are not proof that no lease exists, and a claim controller
that failed at startup must surface as unavailable-with-evidence, never as
silence or an implied ``clear`` (issue #709).
"""

from __future__ import annotations

import argparse
import io
from datetime import UTC, datetime
from typing import cast

import pytest

from rotisserie import cli
from rotisserie.factory_console.commands import lease_preflight
from rotisserie.factory_console.commands.prs import cmd_leases
from rotisserie.factory_console.context import Context
from rotisserie.factory_console.github import JSON, GitHub
from rotisserie.factory_console.service import assign_task, bridge, claimops
from rotisserie.factory_console.service import sync as branch_sync
from rotisserie.factory_console.service.sync import LeaseReport
from rotisserie.factory_console.tracker import Clock, Result
from rotisserie.factory_console.ui import Console, Prompt

REPO = "acme/widgets"
NOW = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)


class FakeGitHub(GitHub):
    def __init__(self) -> None:
        super().__init__(REPO)

    def gh(self, *args: str, stdin: str | None = None, allow_exit_one: bool = False) -> str:
        raise AssertionError(args)

    def repo_api(self, path: str, **kwargs: object) -> JSON:
        if path == "pulls/7":
            return {
                "number": 7,
                "state": "open",
                "title": "Fix roll faces",
                "mergeable_state": "clean",
                "body": "Closes #5",
                "head": {"ref": "work-7", "sha": "a" * 40},
                "labels": [],
                "user": {"login": "factory-bot"},
            }
        if path == "issues/5":
            return {"number": 5, "state": "open", "body": "## Acceptance\n\n- Faces stay visible"}
        raise AssertionError(path)


def context() -> tuple[Context, io.StringIO]:
    stream = io.StringIO()
    console = Console(stream, env={})
    ctx = Context(
        cast(GitHub, FakeGitHub()), console, Prompt(console), Clock(now=lambda: NOW), False
    )
    return ctx, stream


def lease_arguments(**overrides: object) -> argparse.Namespace:
    values: dict[str, object] = {
        "what": ["pr:7"],
        "release_expired": False,
        "via": "direct",
        "verdict": True,
    }
    return argparse.Namespace(**{**values, **overrides})


def test_owner_labels_alone_are_never_clear() -> None:
    report = {
        "source": "labels",
        "rows": [{"target": "#7", "holder": "free", "active": False, "expires_at": ""}],
        "note": "store leases unavailable (RuntimeError); owner labels were consulted",
    }
    found = lease_preflight.verdict(report, ["pr:7"])
    assert found["kind"] == "unavailable"
    assert str(found["verdict"]).startswith("unavailable-with-evidence-")
    assert found["verdict"] != "clear"


def test_an_empty_store_answer_is_clear() -> None:
    found = lease_preflight.verdict({"source": "neon", "rows": []}, ["pr:7"])
    assert found["verdict"] == "clear"


def test_an_active_store_lease_is_held_by_its_holder() -> None:
    report = {
        "source": "neon",
        "rows": [
            {
                "target": "#7",
                "holder": "worker 43 (claim abcd)",
                "active": True,
                "expires_at": "2026-12-20T13:00:00+00:00",
            }
        ],
    }
    found = lease_preflight.verdict(report, ["pr:7"])
    assert found["verdict"] == "held-by-worker-43-claim-abcd"
    assert found["holder"] == "worker 43 (claim abcd)"


def test_a_startup_failure_report_becomes_unavailable_with_its_evidence() -> None:
    report = {
        "status": "unavailable",
        "reason": "the label claim controller failed before publishing a report (failure)",
        "evidence": {"run_url": "https://github.com/acme/widgets/actions/runs/9"},
    }
    found = lease_preflight.verdict(report, ["pr:7"])
    assert str(found["verdict"]).startswith("unavailable-with-evidence-")
    assert "failed before publishing" in str(found["evidence"])
    assert found["url"] == "https://github.com/acme/widgets/actions/runs/9"


def test_leases_verdict_refuses_to_call_empty_labels_clear(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx, stream = context()
    monkeypatch.setattr(
        branch_sync,
        "lease_report",
        lambda *a, **k: LeaseReport("labels", (), "store leases unavailable"),
    )
    outcome = cmd_leases(ctx, lease_arguments())
    assert outcome.result == Result.UNKNOWN
    assert "LEASE_VERDICT=unavailable-with-evidence-" in stream.getvalue()


def test_leases_verdict_reads_a_store_clear(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx, stream = context()
    monkeypatch.setattr(
        branch_sync, "lease_report", lambda *a, **k: LeaseReport("neon", ())
    )
    outcome = cmd_leases(ctx, lease_arguments())
    assert outcome.result == Result.COMPLETED
    assert "LEASE_VERDICT=clear" in stream.getvalue()


def test_leases_verdict_survives_a_claim_controller_startup_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx, stream = context()

    def failed(*args: object, **kwargs: object) -> dict[str, object]:
        raise bridge.BridgeError(
            "the run finished failure: its result could not be downloaded",
            url="https://github.com/acme/widgets/actions/runs/9",
        )

    monkeypatch.setattr(claimops, "leases", failed)
    outcome = cmd_leases(ctx, lease_arguments(via="github"))
    text = stream.getvalue()
    assert outcome.result == Result.UNKNOWN
    assert "LEASE_VERDICT=unavailable-with-evidence-" in text
    assert "https://github.com/acme/widgets/actions/runs/9" in text


def test_a_failed_run_without_an_artifact_reports_its_conclusion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def missing(*args: object, **kwargs: object) -> dict[str, object]:
        raise bridge.BridgeError("its result could not be downloaded")

    monkeypatch.setattr(bridge, "_artifact", missing)
    row = {
        "run_id": 9,
        "status": "completed",
        "conclusion": "failure",
        "url": "https://github.com/acme/widgets/actions/runs/9",
    }
    assert claimops.run_result(cast(GitHub, FakeGitHub()), row) == {
        "result": "unavailable",
        "reason": "its result could not be downloaded",
        "run_conclusion": "failure",
        "run_url": "https://github.com/acme/widgets/actions/runs/9",
    }


def test_every_dispatch_brief_starts_with_the_lease_preflight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(assign_task, "_details", lambda github, kind, number: [])
    monkeypatch.setattr(assign_task, "_criteria", lambda body: [])
    github = cast(GitHub, FakeGitHub())
    for kind in assign_task.KINDS:
        found, task = assign_task.build(github, "pr:7", kind)
        assert found == kind
        text = assign_task.comment("pr:7", "claude", task, "<!-- marker -->")
        assert "baste leases pr:7 --via github --verdict" in text, kind
        assert "LEASE_VERDICT=clear" in text, kind
        assert "NOT proof of no lease" in text, kind
        assert text.index("LEASE_VERDICT") < text.index("1. "), kind


def test_leases_verdict_flag_is_registered() -> None:
    arguments = cli.parser().parse_args(
        ["factory", "--repo", REPO, "leases", "pr:7", "--verdict"]
    )
    assert arguments.verdict is True
    assert arguments.what == ["pr:7"]
