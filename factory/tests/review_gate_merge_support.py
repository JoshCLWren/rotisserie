"""Shared deterministic dependency and clean-merge proof fixtures."""
from __future__ import annotations

from types import ModuleType
from typing import Any

from pytest import MonkeyPatch

from tests.review_gate_support import REVIEWED_HEAD


def _wire_dependency_gate(
    monkeypatch: MonkeyPatch,
    module: ModuleType,
    *,
    branch: str,
    body: str,
    issue_bodies: dict[int, str],
    issue_states: dict[int, str] | None = None,
    issue_labels: dict[int, list[str]] | None = None,
    native_open: list[int] | None = None,
    native_error: bool = False,
    issue_fetch_error: bool = False,
    comments: list[str] | None = None,
    posted: list[str] | None = None,
) -> tuple[list[int], list[str]]:
    """Replace controller GitHub I/O with deterministic dependency fixtures.

    Returns the list of issue numbers fetched through ``target_json`` and the
    set of gh API paths hit for native blocked-by reads.
    """
    fetched: list[int] = []
    native_paths: list[str] = []

    monkeypatch.setattr(
        module,
        "pr_json",
        lambda _pr: {
            "state": "OPEN",
            "isDraft": False,
            "mergeable": "MERGEABLE",
            "headRefOid": REVIEWED_HEAD,
            "headRefName": branch,
            "body": body,
            "labels": [],
        },
    )

    states = issue_states or {}

    def fake_target_json(number: int) -> dict[str, Any]:
        if issue_fetch_error:
            raise RuntimeError("gh failed")
        fetched.append(number)
        return {
            "state": states.get(number, "open"),
            "body": issue_bodies.get(number, ""),
            "labels": [
                {"name": label}
                for label in (issue_labels or {}).get(number, [])
            ],
        }

    monkeypatch.setattr(module, "target_json", fake_target_json)

    def fake_gh_json(args: list[str], **_kwargs: object) -> object:
        del _kwargs
        if args and args[0] == "api" and "dependencies/blocked_by" in args[1]:
            native_paths.append(args[1])
            if native_error:
                raise RuntimeError("gh: blocked-by lookup failed")
            return [
                {"number": number, "state": "open"} for number in (native_open or [])
            ]
        if args and args[0] == "api" and "comments" in args[-1]:
            bodies = comments or []
            return [
                [
                    {
                        "body": text,
                        "user": {"login": "github-actions[bot]"},
                        "author_association": "NONE",
                    }
                    for text in bodies
                ]
            ]
        raise AssertionError(f"unexpected gh call: {args}")

    monkeypatch.setattr(module, "gh_json", fake_gh_json)

    def fake_run_gh(args: list[str], **_kwargs: object) -> object:
        del _kwargs
        if args[:2] == ["issue", "comment"]:
            body = args[args.index("--body") + 1]
            if posted is not None:
                posted.append(body)
            if comments is not None:
                comments.append(body)
            return None
        raise AssertionError(f"unexpected gh write: {args}")

    monkeypatch.setattr(module, "run_gh", fake_run_gh)
    return fetched, native_paths


MERGE_HEAD = "1" * 40


OURS = "2" * 40


THEIRS = "3" * 40


def _merge_world(
    module: Any,
    monkeypatch: MonkeyPatch,
    *,
    brought_in: list[str],
    beyond_base: list[str],
    parents: list[str] | None = None,
    on_base: str = "ahead",
) -> list[str]:
    """Fake the three reads the clean-merge proof needs; returns the paths read."""
    payloads: dict[str, object] = {
        f"repos/{module.REPO}/commits/{MERGE_HEAD}": {
            "sha": MERGE_HEAD,
            "parents": [{"sha": sha} for sha in (parents or [OURS, THEIRS])],
        },
        f"repos/{module.REPO}/compare/{THEIRS}...main": {"status": on_base},
        f"repos/{module.REPO}/compare/{OURS}...{MERGE_HEAD}": {
            "files": [{"filename": name} for name in brought_in]
        },
        f"repos/{module.REPO}/compare/{THEIRS}...{MERGE_HEAD}": {
            "files": [{"filename": name} for name in beyond_base]
        },
    }
    reads: list[str] = []

    def gh_json(args: list[str], **_kw: object) -> object:
        reads.append(args[1])
        return payloads.get(args[1])

    monkeypatch.setattr(module, "gh_json", gh_json)
    return reads
