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
    assert (
        gate([_thread("coderabbitai[bot]")], head=HEAD, has_next_page=False)["decision"] == "pass"
    )
    assert gate([_thread("coderabbitai")], head=HEAD, has_next_page=False)["decision"] == "pass"
    assert gate([_thread("human-reviewer")], head=HEAD, has_next_page=False)["decision"] == "deny"
    assert (
        gate(
            [_thread("coderabbitai[bot]"), _thread("human-reviewer")],
            head=HEAD,
            has_next_page=False,
        )["decision"]
        == "deny"
    )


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


def _factory_finding(severity: str, *replies: str) -> dict:
    import factory_review_findings as findings

    marker = (
        f"<!-- {findings.FINDING_MARKER}:pr-6385:head-{HEAD}:"
        f"severity-{severity}:lines-260-261 -->\n**Non-blocking:** wording."
    )
    nodes = [{"author": {"login": "github-actions"}, "commit": {"oid": HEAD}, "body": marker}]
    nodes += [{"author": {"login": who}, "commit": {"oid": HEAD}, "body": "reply"} for who in replies]
    return {"isResolved": False, "comments": {"pageInfo": {"hasNextPage": False}, "nodes": nodes}}


def test_factory_non_blocking_finding_thread_never_holds_the_head() -> None:
    """#6385: an approved head went back to repair over its own non-blocking note, then got closed."""
    gate = controller_module().interpret_review_threads
    assert (
        gate([_factory_finding("non-blocking")], head=HEAD, has_next_page=False)["decision"]
        == "pass"
    )
    assert (
        gate([_factory_finding("blocking")], head=HEAD, has_next_page=False)["decision"] == "deny"
    )
    assert (
        gate([_factory_finding("non-blocking", "human-reviewer")], head=HEAD, has_next_page=False)[
            "decision"
        ]
        == "deny"
    )
    spoofed = _factory_finding("non-blocking")
    spoofed["comments"]["nodes"][0]["author"] = {"login": "human-reviewer"}
    assert gate([spoofed], head=HEAD, has_next_page=False)["decision"] == "deny"


def test_ready_merge_drain_no_longer_accepts_or_passes_jev_secret() -> None:
    for directory in (REUSABLE, CALLERS):
        path = directory / "factory-ready-merge-drain.yml"
        assert "OPENROUTER_JEV_API_KEY" not in path.read_text(encoding="utf-8"), path
