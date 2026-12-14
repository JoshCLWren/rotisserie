"""``baste parks`` lists the self-heal parks that are benching work."""

from __future__ import annotations

from test_factory_console import (  # type: ignore[import-not-found]
    FakeGitHub,
    fake,
    invoke,
)
from test_factory_console_reopen import (  # type: ignore[import-not-found]
    HEAD,
    marker_comment,
    pull,
    store,
)

__all__ = ["fake", "store"]


def test_parks_lists_the_head_and_reason(fake: FakeGitHub) -> None:
    fake.routes[r"pulls\?state=open"] = [
        pull(state="open", labels=("factory", "factory:review", "factory:parked"))
    ]
    fake.routes["search/issues"] = {"items": [{"number": 5766}]}
    fake.routes[r"issues/5766/comments"] = [marker_comment("loop-parked")]
    code, out = invoke(["parks"])
    assert code == 0
    assert "Self-heal parks (1)" in out
    assert "#5766" in out
    assert HEAD[:12] in out
    assert "Parked it." in out


def test_parks_refuses_an_unreadable_park_history(fake: FakeGitHub) -> None:
    fake.routes[r"pulls\?state=open"] = [
        pull(state="open", labels=("factory", "factory:review", "factory:parked"))
    ]
    fake.routes["search/issues"] = {"items": [{"number": 5766}]}
    fake.routes[r"issues/5766/comments"] = {"message": "Bad credentials"}
    code, out = invoke(["parks"])
    assert code == 4
    assert "Could not prove the factory park list" in out
