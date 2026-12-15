"""Fail-closed carry tests: the decision, the mint, and its strict history read (#520)."""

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


# --- The strict read at the carry boundary ---------------------------------
#
# The carry must never act on incomplete history: any page it cannot prove
# well-formed, any truncation, and any history past the cap is no carry.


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
    with pytest.raises(carry.IncompleteHistory):
        carry.strict_comment_records(lambda _p: payload, base.PR)


@pytest.mark.parametrize(
    "last_page",
    [{"message": "oops"}, None, "", RuntimeError("truncated body"), ["not-an-object"]],
)
def test_a_malformed_later_comment_page_is_incomplete(last_page: object) -> None:
    fetch = _paged_fetch({1: [{}] * 100, 2: last_page, 3: [{"body": "late veto"}]})
    with pytest.raises(carry.IncompleteHistory):
        carry.strict_comment_records(fetch, base.PR)


def test_a_failed_comment_page_fetch_is_incomplete() -> None:
    with pytest.raises(carry.IncompleteHistory):
        carry.strict_comment_records(_paged_fetch({1: RuntimeError("404")}), base.PR)


def test_a_short_well_formed_page_proves_the_history_complete() -> None:
    rows = [{"body": "one"}, {"body": "two"}]
    assert carry.strict_comment_records(_paged_fetch({1: rows}), base.PR) == rows
    assert carry.strict_comment_records(_paged_fetch({1: []}), base.PR) == []


def test_comment_history_at_the_cap_fails_closed() -> None:
    full = {page: [{}] * 100 for page in range(1, 31)}
    assert len(carry.strict_comment_records(_paged_fetch({**full, 31: []}), base.PR)) == 3000
    for probe in ([{"body": "late veto"}], {"message": "oops"}, None, RuntimeError("404")):
        with pytest.raises(carry.IncompleteHistory):
            carry.strict_comment_records(_paged_fetch({**full, 31: probe}), base.PR)


# --- One read, one decision: the grant and the exclusion never disagree ----


def _approval_fetch(pages: dict[int, object]) -> Any:
    api = base.FakeAPI()

    def fetch(path: str) -> object:
        if path.startswith("pulls/"):
            return {
                "state": "open",
                "draft": False,
                "head": {"sha": base.NEW},
                "base": {"ref": "main"},
            }
        if path.startswith("issues/"):
            page = int(path.rsplit("page=", 1)[1])
            payload = pages[page]
            if isinstance(payload, Exception):
                raise payload
            return payload
        return api.fetch(path)

    return fetch


def test_an_incomplete_history_grants_no_carry_and_no_uncertain_exclusion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fetch = _approval_fetch({1: {"message": "oops"}})
    monkeypatch.setattr(carry, "_gh_fetch", lambda _repo: fetch)
    result = carry.approval([base.marker(base.OLD)], pr=base.PR, head=base.NEW, repo="acme/widgets")
    assert result.approvers == set()
    assert result.strict_bodies is None


def test_a_complete_history_shares_one_read_between_grant_and_exclusion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = {"user": {"login": "github-actions[bot]"}, "author_association": "NONE"}
    fetch = _approval_fetch({1: [{**row, "body": base.marker(base.OLD)}]})
    api = base.FakeAPI()
    monkeypatch.setattr(carry, "_gh_fetch", lambda _repo: fetch)
    monkeypatch.setattr(carry, "_gh_diff_fetch", lambda _repo: api.diff_fetch)
    result = carry.approval([base.marker(base.OLD)], pr=base.PR, head=base.NEW, repo="acme/widgets")
    assert result.approvers == {"82"}
    assert result.strict_bodies == [base.marker(base.OLD)]


# --- The mint never acts on a history it cannot prove -----------------------


def _reconcile_with_comment(row: dict[str, Any]) -> tuple[dict[str, object], list[list[str]]]:
    api = base.FakeAPI()

    def fetch(path: str) -> object:
        if path.startswith("pulls/"):
            return {
                "state": "open",
                "draft": False,
                "body": "Closes #9",
                "labels": [
                    {"name": name} for name in ("factory", "factory:review", "factory:unowned")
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
                    {"name": name} for name in ("factory", "factory:review", "factory:unowned")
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


def test_carry_modules_are_listed_for_the_overlay() -> None:
    overlay = Path(base.SCRIPTS).parents[1] / "install" / "overlay-paths.txt"
    listed = overlay.read_text(encoding="utf-8").split()
    assert ".github/scripts/factory_semantic_carry.py" in listed or ".github/scripts/" in listed
    assert (
        ".github/scripts/factory_semantic_carry_rules.py" in listed or ".github/scripts/" in listed
    )
