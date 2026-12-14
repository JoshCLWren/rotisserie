"""Round-7: the self-heal thread listing is proven complete or resolves nothing."""

from __future__ import annotations

from typing import Any

import factory_self_heal_actions as actions
import pytest

from tests.test_factory_self_heal import FIXED, GREPTILE, Hub, Store, budget, pr_node, thread


@pytest.mark.parametrize(
    "shape",
    ["missing-pageinfo", "null-pageinfo", "missing-nodes", "empty-page", "nonboolean-pageinfo"],
)
def test_incomplete_thread_listing_never_resolves(shape: str) -> None:
    """``_thread_pages`` fails closed when outer pagination is unproven."""
    node = pr_node(thread(GREPTILE, FIXED))
    page: dict[str, Any]
    if shape == "missing-pageinfo":
        page = {"nodes": [node]}
    elif shape == "null-pageinfo":
        page = {"nodes": [node], "pageInfo": None}
    elif shape == "missing-nodes":
        page = {"pageInfo": {"hasNextPage": False}}
    elif shape == "empty-page":
        page = {}
    else:
        page = {"nodes": [node], "pageInfo": {"hasNextPage": "no"}}
    hub = Hub()
    hub.thread_pages = [page]
    with pytest.raises(ValueError):
        actions.resolve_answered_threads(hub, Store(), [], budget())
    assert hub.resolved == [] and hub.writes == []


def test_thread_listing_past_the_page_cap_never_resolves() -> None:
    """Ten non-terminal pages are truncation, not a complete listing."""
    node = pr_node(thread(GREPTILE, FIXED))
    hub = Hub()
    hub.thread_pages = [
        {"nodes": [node], "pageInfo": {"hasNextPage": True, "endCursor": f"c{i}"}}
        for i in range(1, 11)
    ]
    with pytest.raises(ValueError, match="cap"):
        actions.resolve_answered_threads(hub, Store(), [], budget())
    assert hub.resolved == [] and hub.writes == []


def test_a_complete_two_page_thread_listing_still_resolves() -> None:
    hub, store = Hub(), Store()
    hub.thread_pages = [
        {"nodes": [], "pageInfo": {"hasNextPage": True, "endCursor": "c1"}},
        {
            "nodes": [pr_node(thread(GREPTILE, FIXED))],
            "pageInfo": {"hasNextPage": False},
        },
    ]
    [done] = actions.resolve_answered_threads(hub, store, [], budget())
    assert hub.resolved == ["PRRT_1"]
    assert "Resolved greptile-apps's thread on src/a.ts in #44" in done["text"]
