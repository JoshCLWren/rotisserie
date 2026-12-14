"""Rounds 7-8: the self-heal thread listing is proven complete or resolves nothing."""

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


# Round-8: connections nested inside one pullRequests node must be proven
# complete too — reviewThreads missing pageInfo/nodes, truncated, or past
# the cap, and the labels connection nested beside it, resolve nothing.


def _nested_node(key: str, value: object) -> dict[str, Any]:
    node = pr_node(thread(GREPTILE, FIXED))
    if value == "MISSING":
        del node[key]
    else:
        node[key] = value
    return node


@pytest.mark.parametrize(
    "listing",
    [
        "MISSING",
        None,
        {},
        {"nodes": None, "pageInfo": {"hasNextPage": False}},
        {"pageInfo": {"hasNextPage": False}},  # missing nodes
        {"nodes": [42], "pageInfo": {"hasNextPage": False}},  # non-object row
        {"nodes": [], "pageInfo": None},
        {"nodes": [], "pageInfo": {}},
        {"nodes": [], "pageInfo": {"hasNextPage": "no"}},
        {"nodes": [], "pageInfo": {"hasNextPage": 0}},
        {"nodes": [], "pageInfo": {"hasNextPage": True}},  # true without cursor
        {"nodes": [], "pageInfo": {"hasNextPage": True, "endCursor": "c1"}},  # truncated
        {"nodes": [{}] * 101, "pageInfo": {"hasNextPage": False}},  # past the cap
    ],
)
def test_unproven_nested_review_threads_never_resolve(listing: object) -> None:
    hub = Hub()
    hub.threads = [_nested_node("reviewThreads", listing)]
    with pytest.raises(ValueError):
        actions.resolve_answered_threads(hub, Store(), [], budget())
    assert hub.resolved == [] and hub.writes == []


@pytest.mark.parametrize(
    "labels",
    [
        "MISSING",
        None,
        {},
        {"nodes": None, "pageInfo": {"hasNextPage": False}},
        {"pageInfo": {"hasNextPage": False}},  # missing nodes
        {"nodes": [{"name": "factory:review"}], "pageInfo": {"hasNextPage": "no"}},
        {"nodes": [], "pageInfo": {"hasNextPage": True, "endCursor": "c1"}},
        {"nodes": [{"name": "factory:review"}] * 101, "pageInfo": {"hasNextPage": False}},
    ],
)
def test_unproven_nested_labels_never_resolve(labels: object) -> None:
    hub = Hub()
    hub.threads = [_nested_node("labels", labels)]
    with pytest.raises(ValueError):
        actions.resolve_answered_threads(hub, Store(), [], budget())
    assert hub.resolved == [] and hub.writes == []


def test_a_malformed_nested_listing_blocks_even_an_earlier_valid_pr() -> None:
    """Validation runs before any resolve: listing order must not matter."""
    hub = Hub()
    valid = {
        **pr_node(thread(GREPTILE, FIXED)),
        "number": 44,
    }
    bad = _nested_node("reviewThreads", {"nodes": [thread(GREPTILE, FIXED)]})
    bad["number"] = 45
    hub.thread_pages = [
        {"nodes": [valid, bad], "pageInfo": {"hasNextPage": False}},
    ]
    with pytest.raises(ValueError):
        actions.resolve_answered_threads(hub, Store(), [], budget())
    assert hub.resolved == [] and hub.writes == []


@pytest.mark.parametrize(
    "comments",
    [
        "MISSING",
        None,
        {},
        {"pageInfo": {"hasNextPage": False}},  # missing nodes
        {"nodes": None, "pageInfo": {"hasNextPage": False}},
        "NONOBJECT",
        {
            "nodes": [{"author": {"login": "greptile-apps"}}] * 101,
            "pageInfo": {"hasNextPage": False},
        },
        {
            "nodes": [],
            "pageInfo": {"hasNextPage": True, "endCursor": "c1"},
        },
    ],
)
def test_unproven_nested_comment_connection_never_resolves(comments: object) -> None:
    """Per-thread comments stay a per-thread skip, now through the strict helper."""
    hub = Hub()
    shape = thread(GREPTILE, FIXED)
    if comments == "MISSING":
        del shape["comments"]
    elif comments == "NONOBJECT":
        # Non-object comment rows: the answered thread must not resolve.
        shape["comments"] = {
            "nodes": [GREPTILE, 42],
            "pageInfo": {"hasNextPage": False},
        }
    else:
        shape["comments"] = comments  # type: ignore[assignment]
    hub.threads = [pr_node(shape)]
    actions.resolve_answered_threads(hub, Store(), [], budget())
    assert hub.resolved == [] and hub.writes == []
