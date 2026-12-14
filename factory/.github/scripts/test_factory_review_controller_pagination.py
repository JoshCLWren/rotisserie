"""The exact-head review gate retries on any unproven thread pagination."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

CONTROLLER_PATH = Path(__file__).parent / "factory-review-controller.py"
HEAD = "a" * 40

pytestmark = pytest.mark.usefixtures("passthrough_line_review")


def load_controller():
    spec = importlib.util.spec_from_file_location(
        "factory_review_controller_pagination", CONTROLLER_PATH
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    "threads",
    [
        {"nodes": []},  # missing outer pageInfo
        {"pageInfo": {"hasNextPage": False}},  # missing outer nodes
        {"nodes": [], "pageInfo": {"hasNextPage": "no"}},  # non-boolean outer marker
        {  # nested comments connection is unproven
            "nodes": [
                {
                    "isResolved": False,
                    "comments": {"nodes": [{"commit": {"oid": HEAD}}]},
                }
            ],
            "pageInfo": {"hasNextPage": False},
        },
    ],
)
def test_review_thread_gate_retries_on_unproven_pagination(
    monkeypatch: pytest.MonkeyPatch, threads: dict
) -> None:
    controller = load_controller()

    def github_json(args: list[str]) -> object:
        if args[1] == "graphql":
            return {"data": {"repository": {"pullRequest": {"reviewThreads": threads}}}}
        if "/comments?" in args[-1]:
            return [[{"commit_id": HEAD}]]
        return [[]]

    monkeypatch.setattr(controller, "gh_json", github_json)
    assert controller.current_head_review_gate(123, HEAD)["decision"] == "retry"
