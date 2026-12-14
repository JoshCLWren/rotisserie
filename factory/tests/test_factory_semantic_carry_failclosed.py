"""Fail-closed repair tests for the semantic carry (#550 review, findings 1-4)."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "semantic_carry_fixtures", Path(__file__).with_name("test_factory_semantic_carry.py")
)
assert _SPEC is not None and _SPEC.loader is not None
base = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(base)

carry = base.carry
exclusion = carry.exclusion


@pytest.mark.parametrize(
    "path",
    [
        "scripts/factory_eligibility.py",
        ".github/scripts/tool.py",
        ".github/scripts/factory_semantic_carry.py",
        "factory/.github/workflows/ci.yml",
        "setup.py",
        "build.py",
        "go.work",
        "go.work.sum",
        "conftest.py",
        "src/other.py",
        "src/config/deep.yaml",
        "src/widget.zzz",
        "..",
        "../escape.py",
        "src//double.py",
        "",
        "  ",
    ],
)
def test_context_and_unclassifiable_paths_void_the_carry(path: str) -> None:
    assert not base.decide(base_side_paths=[path]).carried


def test_inert_documentation_still_carries() -> None:
    assert base.decide(base_side_paths=["docs/deep/notes.txt"]).carried
    assert base.decide(base_side_paths=["NOTICE"]).carried


@pytest.mark.parametrize(
    "resolution",
    [
        carry.Resolution("app.py", None, (None, None)),
        carry.Resolution("app.py", None, ("ours", None)),
        carry.Resolution("app.py", "ours", (None, "ours")),
        carry.Resolution("app.py", "ours", ()),
    ],
)
def test_missing_blob_tokens_void_the_carry(resolution: object) -> None:
    assert not base.decide(resolutions=[resolution]).carried


def test_missing_merge_blobs_void_in_the_comment_scan() -> None:
    api = base.FakeAPI(new_parents=(base.OLD, base.BASE_PARENT), blobs={})
    assert api.carried([base.marker(base.OLD)]) == set()
    blobs = {("app.py", base.OLD): "ours", ("app.py", base.BASE_PARENT): "theirs"}
    api = base.FakeAPI(new_parents=(base.OLD, base.BASE_PARENT), blobs=blobs)
    assert api.carried([base.marker(base.OLD)]) == set()


def test_corrupt_blob_token_voids_in_the_comment_scan() -> None:
    blobs = {
        ("app.py", base.NEW): "",
        ("app.py", base.OLD): "ours",
        ("app.py", base.BASE_PARENT): "theirs",
    }
    api = base.FakeAPI(new_parents=(base.OLD, base.BASE_PARENT), blobs=blobs)
    assert api.carried([base.marker(base.OLD)]) == set()


def test_diff_sections_without_headers_fail_closed() -> None:
    binary = "diff --git a/img.png b/img.png\nBinary files a/img.png and b/img.png differ\n"
    assert carry.changed_paths(binary) is None
    assert carry.changed_paths(base.PATCH + binary) is None
    mode_only = "diff --git a/run.sh b/run.sh\nold mode 100644\nnew mode 100755\n"
    assert carry.changed_paths(mode_only) is None
    assert not base.decide(approved_diff=binary, current_diff=binary).carried


def test_an_unrelated_old_head_never_binds() -> None:
    api = base.FakeAPI(unrelated_head=True)
    assert api.carried([base.marker(base.OLD)]) == set()


def _paged_fetch(pages: dict[int, object]) -> Any:
    def fetch(path: str) -> object:
        page = int(path.rsplit("page=", 1)[1])
        payload = pages[page]
        if isinstance(payload, Exception):
            raise payload
        return payload

    return fetch


@pytest.mark.parametrize(
    "payload",
    [{"message": "oops"}, None, "", "oops", 42, ["not-an-object"], [{}] * 101],
)
def test_a_malformed_first_comment_page_is_incomplete_not_empty(payload: object) -> None:
    with pytest.raises(exclusion.IncompleteHistory):
        exclusion.comment_records(lambda _p: payload, base.PR)


@pytest.mark.parametrize(
    "last_page",
    [{"message": "oops"}, None, "", RuntimeError("truncated body"), ["not-an-object"]],
)
def test_a_malformed_later_comment_page_is_incomplete(last_page: object) -> None:
    fetch = _paged_fetch({1: [{}] * 100, 2: last_page, 3: [{"body": "late veto"}]})
    with pytest.raises(exclusion.IncompleteHistory):
        exclusion.comment_records(fetch, base.PR)


def test_a_short_well_formed_page_proves_the_history_complete() -> None:
    rows = [{"body": "one"}, {"body": "two"}]
    assert exclusion.comment_records(_paged_fetch({1: rows}), base.PR) == rows
    assert exclusion.comment_records(_paged_fetch({1: []}), base.PR) == []


def test_comment_history_at_the_cap_fails_closed() -> None:
    full = {page: [{}] * 100 for page in range(1, 31)}
    assert len(exclusion.comment_records(_paged_fetch({**full, 31: []}), base.PR)) == 3000
    for probe in ([{"body": "late veto"}], {"message": "oops"}, None, RuntimeError("404")):
        with pytest.raises(exclusion.IncompleteHistory):
            exclusion.comment_records(_paged_fetch({**full, 31: probe}), base.PR)


def _reconcile_with_comment(row: dict[str, Any]) -> tuple[dict[str, object], list[list[str]]]:
    api = base.FakeAPI()

    def fetch(path: str) -> object:
        if path.startswith("pulls/"):
            return {
                "state": "open",
                "draft": False,
                "body": "Closes #9",
                "labels": [
                    {"name": name}
                    for name in ("factory", "factory:review", "factory:unowned")
                ],
                "head": {"sha": base.NEW, "ref": "factory/11-9-x"},
                "base": {"ref": "main"},
            }
        if path.startswith("issues/"):
            return [row]
        return api.fetch(path)

    written: list[list[str]] = []
    result = carry.reconcile(
        "acme/widgets",
        base.PR,
        fetch=fetch,
        diff_fetch=api.diff_fetch,
        put_labels=lambda _repo, _pr, names: written.append(names),
    )
    return result, written


def _trusted_row(body: str) -> dict[str, Any]:
    return {"user": {"login": "github-actions[bot]"}, "author_association": "NONE", "body": body}


def _reconcile_with_pages(
    pages: dict[int, object],
) -> tuple[dict[str, object], list[list[str]]]:
    api = base.FakeAPI()

    def fetch(path: str) -> object:
        if path.startswith("pulls/"):
            return {
                "state": "open",
                "draft": False,
                "body": "Closes #9",
                "labels": [
                    {"name": name}
                    for name in ("factory", "factory:review", "factory:unowned")
                ],
                "head": {"sha": base.NEW, "ref": "factory/11-9-x"},
                "base": {"ref": "main"},
            }
        if path.startswith("issues/"):
            return _paged_fetch(pages)(path)
        return api.fetch(path)

    written: list[list[str]] = []
    result = carry.reconcile(
        "acme/widgets",
        base.PR,
        fetch=fetch,
        diff_fetch=api.diff_fetch,
        put_labels=lambda _repo, _pr, names: written.append(names),
    )
    return result, written


def _approval_row() -> dict[str, Any]:
    return _trusted_row(base.marker(base.OLD))


def _veto_row() -> dict[str, Any]:
    return _trusted_row(base.marker(base.OLD, verdict="repair", reviewer="90"))


def test_a_malformed_middle_page_with_a_later_veto_never_mints() -> None:
    pages: dict[int, object] = {
        1: [_approval_row(), *[{}] * 99],
        2: {"message": "oops"},
        3: [_veto_row()],
    }
    result, written = _reconcile_with_pages(pages)
    assert result["minted"] is False
    assert "incomplete" in str(result["reason"])
    assert written == []


@pytest.mark.parametrize(
    "last_page", [None, "", {"message": "oops"}, RuntimeError("truncated body")]
)
def test_a_truncated_last_page_never_mints(last_page: object) -> None:
    result, written = _reconcile_with_pages({1: [_approval_row(), *[{}] * 99], 2: last_page})
    assert result["minted"] is False
    assert "incomplete" in str(result["reason"])
    assert written == []


def test_a_complete_clean_paged_history_still_mints() -> None:
    result, written = _reconcile_with_pages({1: [_approval_row(), *[{}] * 99], 2: [{}]})
    assert result["minted"] is True
    assert written and "factory:approved" in written[0]


def test_a_complete_history_with_a_later_veto_never_mints() -> None:
    result, written = _reconcile_with_pages({1: [_approval_row(), _veto_row()]})
    assert result["minted"] is False
    assert written == []


def test_a_marker_from_an_untrusted_actor_never_mints() -> None:
    row = {
        "user": {"login": "mallory"},
        "author_association": "NONE",
        "body": base.marker(base.OLD),
    }
    result, written = _reconcile_with_comment(row)
    assert result["minted"] is False
    assert written == []


def test_a_marker_from_the_owner_still_mints() -> None:
    row = {
        "user": {"login": "joshclwren"},
        "author_association": "OWNER",
        "body": base.marker(base.OLD),
    }
    result, written = _reconcile_with_comment(row)
    assert result["minted"] is True
    assert written and "factory:approved" in written[0]


def test_controller_comment_pages_fail_closed_on_a_malformed_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    controller = base.load_controller()
    row = {"body": "approval"}
    for pages in (
        [[row], None],
        [[row], {"message": "oops"}],
        [[row], "oops"],
        [[row, "not-an-object"]],
        [row],
        [{"message": "oops"}],
        {"message": "oops"},
        None,
        "oops",
    ):
        monkeypatch.setattr(controller, "gh_json", lambda *_a, _p=pages, **_k: _p)
        with pytest.raises(RuntimeError):
            controller._fetch_issue_comment_records(base.PR)


def test_controller_comment_pages_accept_well_formed_slurp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    controller = base.load_controller()
    first, second = {"body": "one"}, {"body": "two"}
    monkeypatch.setattr(controller, "gh_json", lambda *_a, **_k: [[first], [second]])
    assert controller._fetch_issue_comment_records(base.PR) == [first, second]
    monkeypatch.setattr(controller, "gh_json", lambda *_a, **_k: [[]])
    assert controller._fetch_issue_comment_records(base.PR) == []


def test_slurp_pages_reject_oversized_and_pageless_payloads() -> None:
    for pages in ([[{}] * 101], [], [[{"body": "x"}], None], None, {"message": "oops"}):
        with pytest.raises(RuntimeError):
            exclusion.records_from_slurp_pages(pages)


def test_search_slurp_pages_expand_only_valid_envelopes() -> None:
    row = {"number": 7}
    assert exclusion.search_records_from_slurp_pages([{"total_count": 1, "items": [row]}]) == [row]
    assert exclusion.search_records_from_slurp_pages([{"total_count": 0, "items": []}]) == []
    for pages in ([{"message": "oops"}], None, [], [[row]], [{"items": [{}] * 101}]):
        with pytest.raises(RuntimeError):
            exclusion.search_records_from_slurp_pages(pages)


_CLEAN_REVIEW = {"state": "APPROVED", "commit_id": base.NEW, "user": {"login": "someone"}}
_VETO_REVIEW = {
    "state": "CHANGES_REQUESTED",
    "commit_id": base.NEW,
    "user": {"login": "someone"},
}
_OLD_COMMENT = {"commit_id": base.OLD, "user": {"login": "someone"}}


def _gate_with_pages(monkeypatch: pytest.MonkeyPatch, reviews: object, comments: object) -> Any:
    controller = base.load_controller()

    def fake_gh(args: list[str], **_kwargs: object) -> object:
        joined = " ".join(args)
        if "reviews?per_page=100" in joined:
            return reviews
        if "comments?per_page=100" in joined:
            return comments
        if "graphql" in joined:
            return {
                "data": {
                    "repository": {
                        "pullRequest": {
                            "reviewThreads": {"nodes": [], "pageInfo": {"hasNextPage": False}}
                        }
                    }
                }
            }
        raise AssertionError(f"unexpected gh call: {args}")

    monkeypatch.setattr(controller, "gh_json", fake_gh)
    return controller


@pytest.mark.parametrize(
    "reviews",
    [
        [[_CLEAN_REVIEW], None],
        [[_CLEAN_REVIEW], {"message": "oops"}],
        [{"message": "truncated"}],
        None,
        [[_CLEAN_REVIEW, "not-a-row"]],
        [[_CLEAN_REVIEW] * 101],
        [],
    ],
)
def test_review_gate_retries_on_malformed_review_pages(
    monkeypatch: pytest.MonkeyPatch, reviews: object
) -> None:
    controller = _gate_with_pages(monkeypatch, reviews, [[]])
    assert controller.current_head_review_gate(base.PR, base.NEW)["decision"] == "retry"


@pytest.mark.parametrize(
    "comments",
    [
        [[_OLD_COMMENT], None],
        [[_OLD_COMMENT], {"message": "oops"}],
        [{"message": "truncated"}],
        None,
        [[_OLD_COMMENT, "not-a-row"]],
        [[_OLD_COMMENT] * 101],
        [],
    ],
)
def test_review_gate_retries_on_malformed_inline_comment_pages(
    monkeypatch: pytest.MonkeyPatch, comments: object
) -> None:
    controller = _gate_with_pages(monkeypatch, [[]], comments)
    assert controller.current_head_review_gate(base.PR, base.NEW)["decision"] == "retry"


@pytest.mark.parametrize(
    "comments", [None, [[_OLD_COMMENT], None], [{"message": "oops"}], [[_OLD_COMMENT] * 101]]
)
def test_review_thread_query_required_never_passes_on_malformed_pages(
    monkeypatch: pytest.MonkeyPatch, comments: object
) -> None:
    controller = _gate_with_pages(monkeypatch, [[]], [[]])
    result = controller.review_thread_query_required(comments, head=base.NEW)
    assert result is not None and result["decision"] == "retry"


def test_review_gate_honors_a_complete_veto_and_clean_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vetoed = _gate_with_pages(monkeypatch, [[_VETO_REVIEW]], [[]])
    assert vetoed.current_head_review_gate(base.PR, base.NEW)["decision"] == "deny"
    clean = _gate_with_pages(monkeypatch, [[_CLEAN_REVIEW]], [[_OLD_COMMENT]])
    assert clean.current_head_review_gate(base.PR, base.NEW)["decision"] == "pass"


def test_line_gate_head_files_fail_closed_on_a_malformed_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    controller = _gate_with_pages(monkeypatch, [[]], [[]])
    monkeypatch.setattr(controller, "gh_json", lambda *_a, **_k: [[{"filename": "a.py"}], None])
    with pytest.raises(RuntimeError):
        controller.line_gate.head_files(controller, base.PR)


def test_carry_modules_are_listed_for_the_overlay() -> None:
    overlay = Path(base.SCRIPTS).parents[1] / "install" / "overlay-paths.txt"
    listed = overlay.read_text(encoding="utf-8").split()
    assert ".github/scripts/factory_semantic_carry.py" in listed
    assert ".github/scripts/factory_semantic_carry_rules.py" in listed


def test_paged_records_until_stops_only_on_a_proven_page() -> None:
    pages = {
        "items?per_page=100&page=1": [{"id": 1}] * 100,
        "items?per_page=100&page=2": [{"id": 2}],
    }
    rows = exclusion.paged_records_until(
        lambda path: pages[path], "items", lambda batch: len(batch) < 100
    )
    assert len(rows) == 101


def test_paged_records_until_rejects_a_malformed_page() -> None:
    def fetch(path: str) -> object:
        return [{"id": 1}] * 100 if path.endswith("page=1") else {"message": "rate limited"}

    with pytest.raises(exclusion.IncompleteHistory):
        exclusion.paged_records_until(fetch, "items", lambda batch: len(batch) < 100)
