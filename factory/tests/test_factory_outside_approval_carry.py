"""An outside approval survives a rebase when the PR's own patch is byte-identical."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

import factory_outside_approval as outside
import pytest


_SPEC = importlib.util.spec_from_file_location(
    "outside_approval_fixtures", Path(__file__).with_name("test_factory_outside_approval.py")
)
assert _SPEC is not None and _SPEC.loader is not None
base = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(base)

PATCH = (
    "diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n@@ -10,3 +10,4 @@ def f():\n"
    "     keep = 1\n-    old = 2\n+    new = 3\n+    more = 4\n     tail = 5\n"
)
# The same change after a rebase: other hunk offsets, function label and index line.
REBASED = (
    "diff --git a/app.py b/app.py\nindex 111..222 100644\n--- a/app.py\n+++ b/app.py\n"
    "@@ -42,3 +42,4 @@ def g():\n     keep = 1\n-    old = 2\n+    new = 3\n+    more = 4\n"
    "     tail = 5\n"
)
CHANGED_HUNK = REBASED.replace("+    more = 4", "+    more = 40")
INDENT_ONLY = REBASED.replace("+    more = 4", "+      more = 4")
RESOLVED = REBASED.replace("-    old = 2\n", "-    old = 2\n+    merged = 1\n")


def approval_comment(diff: str, *, at: str = "2026-11-25T18:00:00Z") -> dict[str, Any]:
    identity = outside.patch_identity(diff)
    assert identity is not None
    row = base.verdict("approve", head=base.OLD)
    row["body"] = row["body"].replace(
        "\n\nModel:", f"\n\n{outside.patch_lines(identity)}\n\nModel:", 1
    )
    row["created_at"] = at
    return row


def carry(diff: str | None, **kwargs: Any) -> outside.Approval:
    reader = None if diff is None else (lambda _pr: diff)
    return outside.evaluate(base.fetcher(**kwargs), base.PR, owner="acme", diff=reader)


def test_an_identical_patch_after_a_rebase_is_carried_with_its_evidence() -> None:
    found = carry(REBASED, comments=[approval_comment(PATCH)])
    identity = outside.patch_identity(PATCH)
    assert identity is not None
    assert found.approved, found.reason
    assert found.carried_patch_id == identity[0] == outside.patch_identity(REBASED)[0]  # type: ignore[index]
    assert identity[0] in found.reason
    assert found.head == base.HEAD


@pytest.mark.parametrize("current", [CHANGED_HUNK, INDENT_ONLY, RESOLVED])
def test_any_patch_difference_needs_a_new_approval(current: str) -> None:
    found = carry(current, comments=[approval_comment(PATCH)])
    assert not found.approved
    assert found.reason == "no outside approval on the current head"


def test_a_formal_review_with_patch_lines_is_carried_too() -> None:
    identity = outside.patch_identity(PATCH)
    assert identity is not None
    body = f"Looks right.\n{outside.patch_lines(identity)}\n{base.SONNET}"
    reviews = [base.review("APPROVED", body, commit=base.OLD)]
    assert carry(REBASED, reviews=reviews).approved


@pytest.mark.parametrize("diff", [None, "", "   \n", "not a diff"])
def test_missing_or_unreadable_patch_data_carries_nothing(diff: str | None) -> None:
    assert not carry(diff, comments=[approval_comment(PATCH)]).approved


def test_a_failing_diff_read_carries_nothing() -> None:
    def broken(_pr: int) -> str:
        raise RuntimeError("diff too large")

    found = outside.evaluate(
        base.fetcher(comments=[approval_comment(PATCH)]), base.PR, owner="acme", diff=broken
    )
    assert not found.approved


def test_an_approval_without_patch_lines_is_head_bound() -> None:
    assert not carry(REBASED, comments=[base.verdict("approve", head=base.OLD)]).approved


def test_a_matching_patch_id_with_a_different_digest_is_not_carried() -> None:
    row = approval_comment(INDENT_ONLY)
    assert outside.patch_identity(INDENT_ONLY)[0] == outside.patch_identity(REBASED)[0]  # type: ignore[index]
    assert not carry(REBASED, comments=[row]).approved


def test_the_head_author_model_still_cannot_use_a_carried_approval() -> None:
    found = carry(
        REBASED,
        comments=[approval_comment(PATCH)],
        commit_message="fix\n\nModel: claude-sonnet-5-5",
    )
    assert not found.approved
    assert "authored this PR" in found.reason


def test_a_change_request_after_the_approval_blocks_the_carry() -> None:
    later = base.verdict("changes-requested", head=base.OLD, model="Model: gpt-5.4")
    later["created_at"] = "2026-11-25T19:00:00Z"
    assert not carry(REBASED, comments=[approval_comment(PATCH), later]).approved
    review = base.review("CHANGES_REQUESTED", "Fix it.", login="other", commit=base.OLD)
    review["submitted_at"] = "2026-11-25T19:00:00Z"
    assert not carry(REBASED, comments=[approval_comment(PATCH)], reviews=[review]).approved


def test_a_change_request_before_the_approval_does_not_block_it() -> None:
    earlier = base.review("CHANGES_REQUESTED", "Fix it.", login="other", commit=base.OLD)
    earlier["submitted_at"] = "2026-11-25T10:00:00Z"
    assert carry(REBASED, comments=[approval_comment(PATCH)], reviews=[earlier]).approved


def _with_payload(prefix: str, payload: object) -> Any:
    inner = base.fetcher(comments=[approval_comment(PATCH)])

    def read(path: str) -> object:
        if path.startswith(prefix):
            return payload
        return inner(path)

    return read


@pytest.mark.parametrize("payload", [{"message": "oops"}, None, "", ["not-an-object"]])
def test_a_malformed_comment_page_never_carries(payload: object) -> None:
    found = outside.evaluate(
        _with_payload(f"issues/{base.PR}/comments", payload),
        base.PR,
        owner="acme",
        diff=lambda _pr: REBASED,
    )
    assert not found.approved
    assert "incomplete" in found.reason


def test_a_malformed_reviews_page_never_carries() -> None:
    found = outside.evaluate(
        _with_payload(f"pulls/{base.PR}/reviews", None),
        base.PR,
        owner="acme",
        diff=lambda _pr: REBASED,
    )
    assert not found.approved
    assert "incomplete" in found.reason


def test_a_malformed_commits_page_never_carries() -> None:
    found = outside.evaluate(
        _with_payload(f"pulls/{base.PR}/commits", {"message": "oops"}),
        base.PR,
        owner="acme",
        diff=lambda _pr: REBASED,
    )
    assert not found.approved
    assert "incomplete" in found.reason


def test_an_approval_at_the_current_head_is_not_reported_as_carried() -> None:
    found = carry(REBASED, comments=[base.verdict("approve")])
    assert found.approved
    assert found.carried_patch_id == ""
