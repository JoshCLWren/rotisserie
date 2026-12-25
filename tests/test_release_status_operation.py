"""A delayed release projection cannot overwrite a successor's Accepted."""

from __future__ import annotations

import importlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest

from rotisserie.factory_console import runtime
from rotisserie.factory_console.github import GitHub, GitHubTimeoutError
from rotisserie.factory_console.service.claim_status import (
    STATUS_MARKER,
    project_release_status,
)

REPO = "acme/widgets"
OLD = "11111111-1111-4111-8111-111111111111"
RELEASE = f"Released `agent:old-abcd`; claim `{OLD}`."


@pytest.mark.parametrize(
    "scenario", ["interleaving", "occupied", "write-failure", "short-lease", "write-timeout"]
)
def test_release_status_fences_successor_during_patch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    monkeypatch.setenv("FACTORY_STATE_SQLITE", str(tmp_path / "state.sqlite"))
    ledger = runtime.module("factory_state_ledger")
    core = importlib.import_module("factory_turso_core")
    core.use_store(None)

    def successor() -> Any:
        return ledger.reserve_external(
            REPO,
            "sam",
            "agent.new-abcd",
            [7],
            target="issue:7",
            action="implement",
            head=None,
            observed_wip=0,
            wip_limit=8,
            offer_at=datetime.now(UTC).isoformat(),
        )

    class Fixture:
        repo = REPO
        timeout = 60.0
        body = f"{STATUS_MARKER}\nClaim: `{OLD}`, expires yesterday."
        patches = 0

        def gh(self, *args: str) -> str:
            if args[:3] == ("api", "--paginate", "--slurp"):
                if scenario == "short-lease":
                    core.store().batch([("UPDATE factory_lease SET expires_at=unixepoch()+1", {})])
                return json.dumps([[{"id": 8, "author_association": "OWNER", "body": self.body}]])
            assert args[2:4] == ("--method", "PATCH")
            self.patches += 1
            # This is after the last pre-write check, when the old controller
            # would allow a successor to claim and publish Accepted.
            assert successor()["status"] != "reserved"
            if scenario == "write-timeout":
                raise GitHubTimeoutError("ambiguous remote write")
            if scenario == "write-failure":
                raise RuntimeError("simulated GitHub failure")
            self.body = args[-1].removeprefix("body=")
            return "{}"

    github = Fixture()

    def project() -> str:
        return project_release_status(
            cast(GitHub, github),
            ledger,
            7,
            [RELEASE],
            expected_claim=OLD,
            expected_release=RELEASE,
        )

    try:
        if scenario == "occupied":
            active = successor()
            assert active["status"] == "reserved"
            assert project() == "fence-lost"
            assert github.patches == 0
            assert ledger.external_holder(REPO, 7)["claim_id"] == active["claim_id"]
        elif scenario == "short-lease":
            assert project() == "fence-lost"
            assert github.patches == 0
            assert OLD in github.body
            assert successor()["status"] == "reserved"
        elif scenario == "write-timeout":
            with pytest.raises(GitHubTimeoutError, match="ambiguous remote write"):
                project()
            assert github.patches == 1
            assert ledger.target_lease(REPO, 7)["operation"] == "release-status-projection"
            assert successor()["status"] != "reserved"
        else:
            if scenario == "write-failure":
                with pytest.raises(RuntimeError, match="simulated GitHub failure"):
                    project()
            else:
                assert project() == "written"
                assert RELEASE in github.body
            assert github.patches == 1
            assert ledger.target_lease(REPO, 7) is None
            assert successor()["status"] == "reserved"
    finally:
        core.use_store(None)


@pytest.mark.parametrize("scenario", ["normal", "short-lease", "timeout"])
def test_projection_holds_fence_until_patch_returns(scenario: str) -> None:
    """No PATCH starts without enough time for its bounded transport."""
    from types import ModuleType

    ledger = ModuleType("test_ledger")
    token = "22222222-2222-4222-8222-222222222222"
    held = False

    def acquire(repo: str, holder: str, number: int) -> str:
        nonlocal held
        assert (repo, holder, number) == (REPO, "release-status-projection", 7)
        assert not held
        held = True
        return token

    def release(repo: str, number: int, claim: str, reason: str) -> None:
        nonlocal held
        assert (repo, number, claim) == (REPO, 7, token)
        assert held
        held = False

    ledger.__dict__.update(
        acquire_operation_lease=acquire,
        target_lease=lambda *_: (
            {
                "claim_id": token,
                "remaining_seconds": 1 if scenario == "short-lease" else 300,
            }
            if held
            else None
        ),
        release_operation_lease=release,
    )

    class Fixture:
        repo = REPO
        timeout = 60.0
        patches = 0

        def gh(self, *args: str) -> str:
            if args[:3] == ("api", "--paginate", "--slurp"):
                return json.dumps(
                    [
                        [
                            {
                                "id": 8,
                                "author_association": "OWNER",
                                "body": f"{STATUS_MARKER}\nClaim: `{OLD}`, expires yesterday.",
                            }
                        ]
                    ]
                )
            assert args[2:4] == ("--method", "PATCH")
            assert held
            self.patches += 1
            if scenario == "timeout":
                raise GitHubTimeoutError("ambiguous")
            return "{}"

    github = Fixture()

    def project() -> str:
        return project_release_status(
            cast(GitHub, github),
            ledger,
            7,
            [RELEASE],
            expected_claim=OLD,
            expected_release=RELEASE,
        )

    if scenario == "timeout":
        with pytest.raises(GitHubTimeoutError, match="ambiguous"):
            project()
        assert github.patches == 1
        assert held
    elif scenario == "short-lease":
        assert project() == "fence-lost"
        assert not github.patches
        assert not held
    else:
        assert project() == "written"
        assert github.patches == 1
        assert not held
