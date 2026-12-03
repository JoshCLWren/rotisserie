"""Retired CodeRabbit reviews stay advisory and nothing requests them anymore."""

from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONTROLLER = ROOT / ".github/scripts/factory-review-controller.py"
REUSABLE = ROOT.parent / ".github/workflows"
CALLERS = ROOT / "install/callers"
OVERLAY = ROOT / "install/overlay-paths.txt"
LEGACY_SCRIPT = "hourly_coderabbit_review.py"
REQUEST_COMMAND = "@coderabbitai"
HEAD = "a" * 40


def controller_module():
    spec = importlib.util.spec_from_file_location("retired_rabbit_review_controller", CONTROLLER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _thread(login: str) -> dict:
    return {
        "isResolved": False,
        "comments": {
            "pageInfo": {"hasNextPage": False},
            "nodes": [{"author": {"login": login}, "commit": {"oid": HEAD}}],
        },
    }


def test_exact_head_coderabbit_thread_is_ignored_but_human_thread_blocks() -> None:
    gate = controller_module().interpret_review_threads
    assert gate([_thread("coderabbitai[bot]")], head=HEAD)["decision"] == "pass"
    assert gate([_thread("coderabbitai")], head=HEAD)["decision"] == "pass"
    assert gate([_thread("human-reviewer")], head=HEAD)["decision"] == "deny"
    assert gate([_thread("coderabbitai[bot]"), _thread("human-reviewer")], head=HEAD)["decision"] == "deny"


def test_retired_bot_rest_comments_do_not_require_graphql() -> None:
    gate = controller_module().review_thread_query_required
    only_bot = [[{"user": {"login": "coderabbitai[bot]"}, "commit_id": HEAD}]]
    human = [[{"user": {"login": "other-reviewer"}, "commit_id": HEAD}]]
    assert gate(only_bot, head=HEAD)["decision"] == "pass"
    assert gate(human, head=HEAD) is None


def test_no_supported_workflow_or_installer_requests_coderabbit() -> None:
    workflows = sorted((*REUSABLE.glob("*.yml"), *CALLERS.glob("*.yml")))
    assert workflows
    for path in workflows:
        text = path.read_text(encoding="utf-8")
        assert LEGACY_SCRIPT not in text, path
        assert REQUEST_COMMAND not in text.lower(), path
    assert LEGACY_SCRIPT not in OVERLAY.read_text(encoding="utf-8")


def test_coderabbit_request_script_is_not_installed() -> None:
    assert not (ROOT / ".github/scripts" / LEGACY_SCRIPT).exists()
