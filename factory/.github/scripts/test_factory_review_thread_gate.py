from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPT_DIR = Path(__file__).parent
CONTROLLER_PATH = SCRIPT_DIR / "factory-review-controller.py"
HEAD = "a" * 40
OLD_HEAD = "b" * 40


def load_controller():
    spec = importlib.util.spec_from_file_location("factory_review_controller_thread_gate", CONTROLLER_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_rest_proves_no_current_head_inline_comments_without_graphql(monkeypatch):
    controller = load_controller()
    calls: list[list[str]] = []

    def fake_gh_json(args, **_kwargs):
        calls.append(list(args))
        if "reviews?per_page=100" in args[-1]:
            return [[]]
        if "comments?per_page=100" in args[-1]:
            return [[]]
        raise AssertionError(f"unexpected GraphQL call: {args}")

    monkeypatch.setattr(controller, "gh_json", fake_gh_json)
    result = controller.current_head_review_gate(1507, HEAD)

    assert result == {
        "decision": "pass",
        "reason": "no current-head review thread blockers",
    }
    assert not any("graphql" in call for call in calls)


def test_old_head_inline_comments_do_not_require_graphql(monkeypatch):
    controller = load_controller()
    calls: list[list[str]] = []

    def fake_gh_json(args, **_kwargs):
        calls.append(list(args))
        if "reviews?per_page=100" in args[-1]:
            return [[]]
        if "comments?per_page=100" in args[-1]:
            return [[{"commit_id": OLD_HEAD}]]
        raise AssertionError(f"unexpected GraphQL call: {args}")

    monkeypatch.setattr(controller, "gh_json", fake_gh_json)
    result = controller.current_head_review_gate(1507, HEAD)

    assert result["decision"] == "pass"
    assert not any("graphql" in call for call in calls)


def test_current_head_inline_comment_still_requires_thread_resolution(monkeypatch):
    controller = load_controller()
    calls: list[list[str]] = []

    def fake_gh_json(args, **_kwargs):
        calls.append(list(args))
        if "reviews?per_page=100" in args[-1]:
            return [[]]
        if "comments?per_page=100" in args[-1]:
            return [[{"commit_id": HEAD}]]
        if "graphql" in args:
            return {
                "data": {
                    "repository": {
                        "pullRequest": {
                            "reviewThreads": {
                                "nodes": [
                                    {
                                        "isResolved": False,
                                        "comments": {
                                            "nodes": [{"commit": {"oid": HEAD}}],
                                            "pageInfo": {"hasNextPage": False},
                                        },
                                    }
                                ],
                                "pageInfo": {"hasNextPage": False},
                            }
                        }
                    }
                }
            }
        raise AssertionError(f"unexpected call: {args}")

    monkeypatch.setattr(controller, "gh_json", fake_gh_json)
    result = controller.current_head_review_gate(1507, HEAD)

    assert result == {
        "decision": "deny",
        "reason": "current head has an unresolved review thread",
    }
    assert any("graphql" in call for call in calls)


def test_missing_review_comment_commit_id_fails_closed_to_graphql(monkeypatch):
    controller = load_controller()
    calls: list[list[str]] = []

    def fake_gh_json(args, **_kwargs):
        calls.append(list(args))
        if "reviews?per_page=100" in args[-1]:
            return [[]]
        if "comments?per_page=100" in args[-1]:
            return [[{"commit_id": None}]]
        if "graphql" in args:
            return {
                "data": {
                    "repository": {
                        "pullRequest": {
                            "reviewThreads": {
                                "nodes": [],
                                "pageInfo": {"hasNextPage": False},
                            }
                        }
                    }
                }
            }
        raise AssertionError(f"unexpected call: {args}")

    monkeypatch.setattr(controller, "gh_json", fake_gh_json)
    result = controller.current_head_review_gate(1507, HEAD)

    assert result["decision"] == "pass"
    assert any("graphql" in call for call in calls)


def test_quota_only_greptile_review_does_not_block_current_head(monkeypatch):
    """Credits are optional; a current-head quota notice is not a code finding."""
    controller = load_controller()

    def fake_gh_json(args, **_kwargs):
        if "reviews?per_page=100" in args[-1]:
            return [[{
                "user": {"login": "greptile-apps[bot]"},
                "state": "COMMENTED",
                "commit_id": HEAD,
                "body": "JoshCLWren has reached the 50-credit limit for trial accounts.",
            }]]
        if "comments?per_page=100" in args[-1]:
            return [[]]
        raise AssertionError(f"unexpected API call: {args}")

    monkeypatch.setattr(controller, "gh_json", fake_gh_json)
    assert controller.current_head_review_gate(1507, HEAD)["decision"] == "pass"
    assert (
        controller.interpret_required_checks(
            [{"name": "CI Summary", "state": "SUCCESS"}], command_status=0, stderr=""
        )["decision"]
        == "pass"
    )
    assert (
        controller.interpret_required_checks(
            [{"name": "CI Summary", "state": "FAILURE"}], command_status=1, stderr=""
        )["decision"]
        == "deny"
    )


def _unresolved_thread(comments: object) -> list[dict[str, object]]:
    return [{"isResolved": False, "comments": comments}]


def _comments(page_info: object) -> dict[str, object]:
    comments: dict[str, object] = {"nodes": [{"commit": {"oid": OLD_HEAD}}]}
    if page_info != "MISSING":
        comments["pageInfo"] = page_info
    return comments


@pytest.mark.parametrize(
    "page_info",
    ["MISSING", None, {}, {"hasNextPage": "no"}, {"hasNextPage": 0}, {"hasNextPage": 1}, "yes"],
)
def test_interpret_rejects_unproven_nested_comment_pagination(page_info: object) -> None:
    """Round-6: missing/non-boolean nested pageInfo is retry, never complete."""
    controller = load_controller()
    result = controller.interpret_review_threads(
        _unresolved_thread(_comments(page_info)), head=HEAD, has_next_page=False
    )
    assert result["decision"] == "retry"


@pytest.mark.parametrize("outer", [None, "no", 0, 1, ""])
def test_interpret_rejects_unproven_outer_pagination(outer: object) -> None:
    controller = load_controller()
    result = controller.interpret_review_threads(
        _unresolved_thread(_comments({"hasNextPage": False})), head=HEAD, has_next_page=outer
    )
    assert result["decision"] == "retry"


def test_interpret_outer_pagination_has_no_lenient_default() -> None:
    controller = load_controller()
    nodes = _unresolved_thread(_comments({"hasNextPage": False}))
    assert controller.interpret_review_threads(nodes, head=HEAD)["decision"] == "retry"
    assert (
        controller.interpret_review_threads(nodes, head=HEAD, has_next_page=True)["decision"]
        == "retry"
    )
    assert (
        controller.interpret_review_threads(nodes, head=HEAD, has_next_page=False)["decision"]
        == "pass"
    )


def _gate_with_graphql_threads(monkeypatch, threads: object):
    controller = load_controller()

    def fake_gh_json(args, **_kwargs):
        if "reviews?per_page=100" in args[-1]:
            return [[]]
        if "comments?per_page=100" in args[-1]:
            return [[{"commit_id": HEAD}]]
        if "graphql" in args:
            return {"data": {"repository": {"pullRequest": {"reviewThreads": threads}}}}
        raise AssertionError(f"unexpected call: {args}")

    monkeypatch.setattr(controller, "gh_json", fake_gh_json)
    return controller.current_head_review_gate(1507, HEAD)


@pytest.mark.parametrize(
    "threads",
    [
        {"nodes": []},
        {"nodes": [], "pageInfo": None},
        {"nodes": [], "pageInfo": {"hasNextPage": "no"}},
        {"nodes": [], "pageInfo": {"hasNextPage": True}},
        {
            "nodes": _unresolved_thread({"nodes": [{"commit": {"oid": HEAD}}]}),
            "pageInfo": {"hasNextPage": False},
        },
        {
            "nodes": _unresolved_thread(_comments({"hasNextPage": 0})),
            "pageInfo": {"hasNextPage": False},
        },
        None,
    ],
)
def test_current_head_gate_graphql_unproven_pagination_retries(
    monkeypatch, threads: object
) -> None:
    assert _gate_with_graphql_threads(monkeypatch, threads)["decision"] == "retry"


def _load_line_gate():
    spec = importlib.util.spec_from_file_location(
        "factory_review_line_gate_under_test", SCRIPT_DIR / "factory_review_line_gate.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("page_info", ["MISSING", None, {"hasNextPage": "no"}])
def test_line_gate_superseded_rejects_unproven_pagination(page_info: object) -> None:
    controller = load_controller()
    line_gate = _load_line_gate()
    connection: dict[str, object] = {"nodes": []}
    if page_info != "MISSING":
        connection["pageInfo"] = page_info
    payload = {"data": {"repository": {"pullRequest": {"reviewThreads": connection}}}}
    ctl = SimpleNamespace(
        REPO="acme/widgets",
        gh_json=lambda _args, **_kwargs: payload,
        json_object=controller.json_object,
    )
    with pytest.raises(RuntimeError, match="pagination"):
        line_gate.superseded(ctl, pr=1507, head=HEAD, verdict="approve")


def _line_gate_superseded(connection: object) -> list[str]:
    controller = load_controller()
    line_gate = _load_line_gate()
    payload = {"data": {"repository": {"pullRequest": {"reviewThreads": connection}}}}
    ctl = SimpleNamespace(
        REPO="acme/widgets",
        gh_json=lambda _args, **_kwargs: payload,
        json_object=controller.json_object,
    )
    return line_gate.superseded(ctl, pr=1507, head=HEAD, verdict="approve")


@pytest.mark.parametrize(
    "connection",
    [
        {"pageInfo": {"hasNextPage": False}},  # missing nodes (round-7)
        {"nodes": None, "pageInfo": {"hasNextPage": False}},
        {"nodes": [{} for _ in range(101)], "pageInfo": {"hasNextPage": False}},
        {"nodes": [], "pageInfo": {"hasNextPage": True, "endCursor": "c1"}},
    ],
)
def test_line_gate_superseded_rejects_incomplete_thread_connection(
    connection: object,
) -> None:
    with pytest.raises(RuntimeError):
        _line_gate_superseded(connection)


def test_line_gate_superseded_accepts_a_complete_thread_connection() -> None:
    complete = {"nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}}
    assert _line_gate_superseded(complete) == []
    # A thread node carries its nested comments(first:1) connection; a
    # multi-comment thread (hasNextPage true with a cursor) still proves the
    # first comment the superseded decision reads.
    node = {
        "id": "T1",
        "comments": {"nodes": [], "pageInfo": {"hasNextPage": False}},
    }
    with_a_node = {"nodes": [node], "pageInfo": {"hasNextPage": False}}
    assert _line_gate_superseded(with_a_node) == []
    multi = {
        "id": "T1",
        "comments": {
            "nodes": [{"body": "x"}],
            "pageInfo": {"hasNextPage": True, "endCursor": "c1"},
        },
    }
    assert (
        _line_gate_superseded({"nodes": [multi], "pageInfo": {"hasNextPage": False}}) == []
    )


@pytest.mark.parametrize(
    "comments",
    [
        "MISSING",
        None,
        {},
        {"pageInfo": {"hasNextPage": False}},  # missing nodes
        {"nodes": None, "pageInfo": {"hasNextPage": False}},
        {"nodes": [42], "pageInfo": {"hasNextPage": False}},  # non-object row
        {"nodes": []},  # missing pageInfo
        {"nodes": [], "pageInfo": {"hasNextPage": "no"}},
        {"nodes": [], "pageInfo": {"hasNextPage": True}},  # true without cursor
        {"nodes": [{}] * 101, "pageInfo": {"hasNextPage": False}},  # past the cap
    ],
)
def test_line_gate_superseded_rejects_unproven_nested_comments(comments: object) -> None:
    """Round-8: the nested comments connection is proven, not defaulted."""
    node: dict[str, object] = {"id": "T1"}
    if comments != "MISSING":
        node["comments"] = comments
    connection = {"nodes": [node], "pageInfo": {"hasNextPage": False}}
    with pytest.raises(RuntimeError):
        _line_gate_superseded(connection)


def test_interpret_rejects_over_cap_and_unproven_thread_rows() -> None:
    """Round-8: caps and boolean isResolved apply at every nesting level."""
    controller = load_controller()
    old_thread = _unresolved_thread(_comments({"hasNextPage": False}))
    over_cap = old_thread * 101
    assert (
        controller.interpret_review_threads(over_cap, head=HEAD, has_next_page=False)[
            "decision"
        ]
        == "retry"
    )
    wide_comments = {"nodes": [{"commit": {"oid": OLD_HEAD}}] * 101, "pageInfo": {"hasNextPage": False}}
    assert (
        controller.interpret_review_threads(
            _unresolved_thread(wide_comments), head=HEAD, has_next_page=False
        )["decision"]
        == "retry"
    )
    for resolved in ("false", 1, None):
        node = {"isResolved": resolved, "comments": _comments({"hasNextPage": False})}
        assert (
            controller.interpret_review_threads([node], head=HEAD, has_next_page=False)[
                "decision"
            ]
            == "retry"
        )
    missing_resolved = {"comments": _comments({"hasNextPage": False})}
    assert (
        controller.interpret_review_threads(
            [missing_resolved], head=HEAD, has_next_page=False
        )["decision"]
        == "retry"
    )
