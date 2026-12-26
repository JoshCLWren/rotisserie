"""The coordinator sees the same failed issue hold as the dispatcher."""

import json

import pytest
from test_factory_console import (  # type: ignore[import-not-found]
    START,
    FakeGitHub,
    fake,
    invoke,
    open_issue,
    why_routes,
)

from rotisserie.factory_console import runtime

__all__ = ["fake"]


def test_why_names_failed_handoff_hold_and_summary_does_not_offer_issue(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    why_routes(fake, [open_issue(76, "factory:unowned"), open_issue(77, "factory:unowned")])
    limit = int(runtime.module("factory_work_policy").FACTORY_NO_DIFF_RETRY_LIMIT)
    rows = [
        {
            "kind": "issue",
            "number": 76,
            "epoch": int(START.timestamp()) - i,
            "reason": "agent-failed-handoff",
        }
        for i in range(limit)
    ]
    receipts = runtime.module("factory_release_receipts")
    monkeypatch.setattr(receipts, "read", lambda *_args, **_kwargs: rows)
    code, why = invoke(["why", "76"])
    assert code == 0 and f"{limit} failed handoffs without pushed progress" in why
    code, summary = invoke(["--json", "why"])
    assert code == 0 and json.loads(summary)["ready"] == [77]
