"""``baste why`` and ``baste ready`` judge store claims and intake gates the same way."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_factory_console import (  # type: ignore[import-not-found]
    REPO,
    FakeGitHub,
    GitHub,
    factory_pr,
    invoke,
    open_issue,
    why_routes,
)

from rotisserie.factory_console import runtime
from rotisserie.factory_console.service import sync


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    gh = FakeGitHub()
    monkeypatch.setattr(
        GitHub,
        "_run",
        lambda self, args, stdin=None, allow_exit_one=False: gh(self, args, stdin=stdin),
    )
    return gh


def claim(number: int, *, live: bool) -> dict[str, Any]:
    return {
        "key": f"factory-lease-v1:{REPO}:target:{number}",
        "claim_id": f"claim-{number}",
        "operation": "external:alice/codex",
        "expires_at": "2026-12-21T00:00:00+00:00",
        "active": live,
        "wip": True,
    }


def store(monkeypatch: pytest.MonkeyPatch, claims: list[dict[str, Any]]) -> None:
    ledger = SimpleNamespace(list_leases=lambda repo: claims)
    monkeypatch.setattr(sync, "load_ledger", lambda env=None: (ledger, ""))


def answers(number: int) -> tuple[str, bool, list[str]]:
    """``why``'s text, whether ``ready`` offers the issue, and ``ready``'s reasons."""
    code, out = invoke(["why", f"issue:{number}"])
    assert code == 0, out
    code, raw = invoke(["ready", "--json"])
    assert code == 0, raw
    data = json.loads(raw)
    data = data.get("data", data)
    offered = any(item["target"] == f"issue:{number}" for item in data["ready"])
    reasons = [r for h in data["held"] if h["target"] == f"issue:{number}" for r in h["reasons"]]
    return out, offered, reasons


def limit() -> int:
    return runtime.setting_integer("FACTORY_PR_WIP_LIMIT", {})


def test_expired_claims_do_not_fill_the_open_work_limit(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    why_routes(fake, [open_issue(41, "factory:unowned")])
    store(monkeypatch, [claim(n, live=False) for n in range(100, 100 + limit() + 3)])
    out, offered, reasons = answers(41)
    assert offered, reasons
    assert "Eligible now" in out


@pytest.mark.parametrize("live", [True, False])
def test_only_a_live_claim_holds_its_own_issue_in_both(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch, live: bool
) -> None:
    why_routes(fake, [open_issue(41, "factory:unowned")])
    store(monkeypatch, [claim(41, live=live)])
    out, offered, reasons = answers(41)
    assert offered is not live, reasons
    assert ("Eligible now" in out) is not live
    assert any("store lease on #41" in reason for reason in reasons) is live
    assert ("store lease on #41" in out) is live


def test_a_full_limit_is_named_with_its_numbers_in_both(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    why_routes(fake, [open_issue(41, "factory:unowned")])
    full = limit() + 3
    store(monkeypatch, [claim(n, live=True) for n in range(100, 100 + full)])
    out, offered, reasons = answers(41)
    assert not offered
    assert "Eligible now" not in out
    words = f"{full} of {limit()}"
    assert any(words in r and "FACTORY_PR_WIP_LIMIT" in r for r in reasons), reasons
    assert words in out
    assert not any("current policy" in r for r in reasons)


def test_an_issue_that_needs_a_split_says_so_in_both(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    why_routes(fake, [open_issue(41, "factory:unowned", "umbrella")])
    store(monkeypatch, [])
    out, offered, reasons = answers(41)
    assert not offered
    assert any("split" in r and "umbrella" in r for r in reasons), reasons
    assert "umbrella" in out


def full_review_backlog() -> list[dict[str, Any]]:
    count = runtime.setting_integer("FACTORY_REVIEW_BACKLOG_LIMIT", {})
    return [factory_pr(300 + n, 200 + n, "factory:review") for n in range(count)]


@pytest.mark.parametrize("stage", ["legacy", "canary"])
def test_urgent_issues_past_the_one_reserve_slot_say_why_in_both(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    """``canary`` intake blocks the unchosen urgent issues with ``backpressure``."""
    urgent = [open_issue(n, "factory:unowned", "priority:P0") for n in (41, 42, 43)]
    why_routes(fake, urgent, full_review_backlog(), stage=stage)
    store(monkeypatch, [])
    out, offered, reasons = answers(41)
    assert offered, reasons
    assert "Eligible now" in out
    backlog = runtime.setting_integer("FACTORY_REVIEW_BACKLOG_LIMIT", {})
    for number in (42, 43):
        out, offered, reasons = answers(number)
        assert not offered
        assert "Eligible now" not in out
        words = f"{backlog} pull requests are waiting"
        assert any(words in r and "FACTORY_REVIEW_BACKLOG_LIMIT" in r for r in reasons), reasons
        assert any("#41" in r for r in reasons), reasons
        assert words in out


def test_a_repair_held_by_the_open_work_limit_does_not_blame_the_repair_setting(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    conflicted = factory_pr(300, 200, "factory:changes-requested")
    conflicted.update(mergeable="CONFLICTING", mergeStateStatus="DIRTY")
    why_routes(fake, [], [conflicted])
    store(monkeypatch, [claim(n, live=True) for n in range(100, 100 + limit())])
    code, raw = invoke(["ready", "--json"])
    assert code == 0, raw
    data = json.loads(raw)
    data = data.get("data", data)
    reasons = [r for h in data["held"] if h["target"] == "pr:300" for r in h["reasons"]]
    words = f"{limit()} of {limit()}, setting FACTORY_PR_WIP_LIMIT"
    assert any(words in r for r in reasons), data["held"]
    assert not any("FACTORY_WIP_REPAIR" in r for r in reasons), reasons
