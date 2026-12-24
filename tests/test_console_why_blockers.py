"""``baste why`` must judge a blocker by its state, not by the body text alone.

A closed or merged blocker stays in the issue body's "Blocked by" line but holds
nothing. The console used to print it as an active blocker, which read as
"blocked" even while the verdict said "Eligible now".
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_factory_console import (  # type: ignore[import-not-found]
    FakeGitHub,
    GitHub,
    invoke,
    open_issue,
    why_routes,
)


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    gh = FakeGitHub()
    monkeypatch.setattr(
        GitHub,
        "_run",
        lambda self, args, stdin=None, allow_exit_one=False: gh(self, args, stdin=stdin),
    )
    return gh


def test_why_does_not_call_a_closed_blocker_a_blocker(fake: FakeGitHub) -> None:
    why_routes(fake, [open_issue(41, "factory:unowned", body="Blocked by #6641")])
    fake.routes[r"issues/6641$"] = {"state": "closed"}
    code, out = invoke(["why", "issue:41"])
    assert code == 0
    assert "Eligible now" in out
    assert "Closed blocker #6641 (no longer blocking)" in out
    assert "Blocked by #6641" not in out


@pytest.mark.parametrize(
    "reference",
    ["other/widgets#1", "[#1](https://github.com/other/widgets/issues/1?x=1#issuecomment-42)"],
)
def test_why_resolves_each_declared_ref_in_its_own_repository(
    fake: FakeGitHub, reference: str
) -> None:
    why_routes(
        fake,
        [
            open_issue(
                41,
                "factory:unowned",
                body=f"Blocked by #1, {reference} and #3",
            ),
            open_issue(1, "factory:unowned"),
        ],
    )
    fake.routes[r"repos/other/widgets/issues/1$"] = {"state": "closed"}
    # Missing issue #3 deliberately has no successful GitHub state response.
    code, out = invoke(["why", "issue:41"])
    assert code == 0
    assert "Declared dependency #1: open" in out
    assert "Declared dependency other/widgets#1: closed" in out
    assert "Declared dependency #3: unknown" in out
    assert "Closed blocker #3" not in out
