"""`baste unstick` still picks a proven model when secrets cannot be listed.

A fine-grained token or sandboxed session can read the published track record
but not the repository's secret names. A provider whose model delivered pull
requests in that window was set up when it ran, and the worker checks its
credentials again at start, so the planner keeps it as a candidate and says
setup was not verified.
"""

from __future__ import annotations

import json

import pytest
from test_factory_console import (  # type: ignore[import-not-found]
    FULL_BACKLOG,
    FakeGitHub,
    fake,
    invoke,
    live_catalog,
    unstick_routes,
)

from rotisserie.factory_console.service import providers

__all__ = ["fake", "live_catalog"]


def test_unstick_uses_proven_models_when_secrets_are_unreadable(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    unstick_routes(fake, FULL_BACKLOG)
    monkeypatch.setattr(providers, "secret_names", lambda github: None)
    code, out = invoke(["--json", "unstick", "--dry-run"])
    plan = json.loads(out)["plan"]
    assert code == 0
    # With secrets readable, z-ai is skipped for a missing key; unreadable,
    # its better delivery record makes it the pick.
    assert {item["model"] for item in plan["assignments"]} == {"z-ai/glm-9"}
    assert "the worker checks setup at start" in plan["model_choice"]


def test_an_empty_secret_list_still_means_not_set_up(fake: FakeGitHub) -> None:
    unstick_routes(fake, FULL_BACKLOG)
    fake.routes["secret-list"] = []
    code, out = invoke(["unstick", "--dry-run"])
    assert code == 3
    assert "No set-up, unpaused model" in out
