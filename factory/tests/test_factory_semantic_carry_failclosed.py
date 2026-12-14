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


def test_comment_history_at_the_cap_fails_closed() -> None:
    capped = [{}] * 3000
    assert not carry._history_complete(lambda _p: [{"body": "late veto"}], base.PR, capped)
    assert carry._history_complete(lambda _p: [], base.PR, capped)

    def boom(_path: str) -> object:
        raise RuntimeError("404 Not Found")

    assert not carry._history_complete(boom, base.PR, capped)
    assert carry._history_complete(boom, base.PR, capped[:2999])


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
    assert ".github/scripts/factory_semantic_carry.py" in listed
    assert ".github/scripts/factory_semantic_carry_rules.py" in listed
