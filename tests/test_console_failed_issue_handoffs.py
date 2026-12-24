"""The coordinator sees the same failed issue hold as the dispatcher."""

import json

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


def test_why_names_failed_handoff_hold_and_summary_does_not_offer_issue(fake: FakeGitHub) -> None:
    why_routes(fake, [open_issue(76, "factory:unowned"), open_issue(77, "factory:unowned")])
    limit = int(runtime.module("factory_work_policy").FACTORY_NO_DIFF_RETRY_LIMIT)
    fake.routes["issues/comments"] = [
        [
            {
                "author_association": "OWNER",
                "body": (
                    "<!-- widgets-factory-claim-released-v3:issue-76:worker:"
                    f"{int(START.timestamp()) - i}:agent-failed-handoff -->"
                ),
            }
            for i in range(limit)
        ]
    ]
    code, why = invoke(["why", "76"])
    assert code == 0 and f"{limit} failed handoffs without pushed progress" in why
    code, summary = invoke(["--json", "why"])
    assert code == 0 and json.loads(summary)["ready"] == [77]
