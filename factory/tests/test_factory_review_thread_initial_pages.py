"""Round-6: initial pages are validated, not just subsequent ones.

``factory_fetch_review_threads`` must prove the first thread page and each
thread's initial nested ``comments`` connection complete: a malformed,
empty-``{}``, or truncated-final first page fails the fetch, and a malformed
initial comments connection is kept only marked ``commentsIncomplete`` --
never silently complete in the normalized document or the sidecar.
"""

from __future__ import annotations

import json
from pathlib import Path

from tests.test_factory_review_thread_pagination import (
    DONE,
    MORE,
    collect,
    comment,
    comments_doc,
    install_fake_gh,
    run_bash,
    threads_doc,
)


def thread_with(comments: object) -> dict[str, object]:
    return {
        "id": "PRRT_x",
        "isResolved": False,
        "isOutdated": False,
        "path": "app/x.py",
        "line": 3,
        "originalLine": 3,
        "comments": comments,
    }


GREPTILE = comment("greptile-apps", "finding")


def valid_comments() -> dict[str, object]:
    return {"totalCount": 1, "pageInfo": DONE, "nodes": [GREPTILE]}


MALFORMED_INITIAL_COMMENTS: dict[str, object] = {
    "missing-pageinfo": {"totalCount": 1, "nodes": [GREPTILE]},
    "null-pageinfo": {"totalCount": 1, "pageInfo": None, "nodes": [GREPTILE]},
    "empty-pageinfo": {"totalCount": 1, "pageInfo": {}, "nodes": [GREPTILE]},
    "nonboolean-pageinfo": {
        "totalCount": 1,
        "pageInfo": {"hasNextPage": "no"},
        "nodes": [GREPTILE],
    },
    "zero-pageinfo": {"totalCount": 1, "pageInfo": {"hasNextPage": 0}, "nodes": [GREPTILE]},
    "empty-comments": {},
    "null-comments": None,
    "missing-nodes": {"totalCount": 1, "pageInfo": DONE},
    "null-nodes": {"totalCount": 1, "pageInfo": DONE, "nodes": None},
    "oversized-nodes": {"totalCount": 101, "pageInfo": DONE, "nodes": [GREPTILE] * 101},
    "nonobject-node": {"totalCount": 1, "pageInfo": DONE, "nodes": [42]},
    "bad-total-count": {"totalCount": "many", "pageInfo": DONE, "nodes": [GREPTILE]},
    "true-null-cursor": {
        "totalCount": 2,
        "pageInfo": {"hasNextPage": True, "endCursor": None},
        "nodes": [GREPTILE],
    },
    "true-missing-cursor": {
        "totalCount": 2,
        "pageInfo": {"hasNextPage": True},
        "nodes": [GREPTILE],
    },
    "true-empty-cursor": {
        "totalCount": 2,
        "pageInfo": {"hasNextPage": True, "endCursor": ""},
        "nodes": [GREPTILE],
    },
}


def fetch(tmp_path: Path, pages: str | None) -> tuple[int, dict[str, object]]:
    env = install_fake_gh(tmp_path, {"threads": pages, "node": comments_doc([], DONE)})
    out = tmp_path / "threads.json"
    result = run_bash(f"factory_fetch_review_threads acme/widgets 42 {out}", env)
    doc = json.loads(out.read_text()) if out.exists() and out.stat().st_size else {}
    return result.returncode, doc


def test_fetch_marks_malformed_initial_comments_incomplete(tmp_path: Path) -> None:
    for name, comments in MALFORMED_INITIAL_COMMENTS.items():
        case_dir = tmp_path / name
        case_dir.mkdir()
        code, doc = fetch(case_dir, threads_doc([thread_with(comments)], DONE))
        assert code == 0, name
        nodes = doc["data"]["repository"]["pullRequest"]["reviewThreads"]["nodes"]  # type: ignore[index]
        assert nodes[0]["commentsIncomplete"] is True, name


def test_collect_withholds_sidecar_for_malformed_initial_comments(tmp_path: Path) -> None:
    for name, comments in MALFORMED_INITIAL_COMMENTS.items():
        case_dir = tmp_path / name
        case_dir.mkdir()
        text = collect(case_dir, {"threads": threads_doc([thread_with(comments)], DONE)})
        assert "INCOMPLETE REVIEW DATA" in text, name
        assert "thread comments" in text, name
        assert not (case_dir / "findings.md.open.json").exists(), name


def test_collect_missing_initial_pageinfo_on_greptile_thread_is_incomplete(tmp_path: Path) -> None:
    """The round-6 repro: malformed initial comments must not read complete."""
    text = collect(
        tmp_path,
        {"threads": threads_doc([thread_with({"nodes": [GREPTILE], "totalCount": 1})], DONE)},
    )
    assert "[INCOMPLETE: not every comment on this thread could be fetched" in text
    assert not (tmp_path / "findings.md.open.json").exists()


def test_fetch_rejects_truncated_or_malformed_outer_pages(tmp_path: Path) -> None:
    valid = thread_with(valid_comments())
    cases: dict[str, str | None] = {
        "gh-failure": None,
        "empty-output": "",
        "single-empty-object": "{}",
        "final-page-has-next": threads_doc([valid], MORE),
        "final-of-two-has-next": "\n".join(
            [threads_doc([valid], MORE), threads_doc([valid], MORE)]
        ),
        "initial-missing-pageinfo": "\n".join(
            [threads_doc([valid], None), threads_doc([valid], DONE)]
        ),
        "initial-nonboolean-pageinfo": threads_doc(
            [valid],
            {"hasNextPage": "no", "endCursor": "c1"},  # type: ignore[dict-item]
        ),
        "nonlast-true-null-cursor": "\n".join(
            [
                threads_doc([valid], {"hasNextPage": True, "endCursor": None}),
                threads_doc([valid], DONE),
            ]
        ),
        "malformed-middle-page": "\n".join(
            [threads_doc([valid], MORE), "{}", threads_doc([valid], DONE)]
        ),
        "truncated-json": threads_doc([valid], DONE)[:20],
    }
    for name, pages in cases.items():
        case_dir = tmp_path / name
        case_dir.mkdir()
        code, _doc = fetch(case_dir, pages)
        assert code != 0, name


def test_fetch_accepts_complete_pages_with_valid_initial_comments(tmp_path: Path) -> None:
    code, doc = fetch(tmp_path, threads_doc([thread_with(valid_comments())], DONE))
    assert code == 0
    nodes = doc["data"]["repository"]["pullRequest"]["reviewThreads"]["nodes"]  # type: ignore[index]
    assert nodes[0].get("commentsIncomplete") is None


def test_collect_final_page_has_next_is_incomplete_data(tmp_path: Path) -> None:
    text = collect(
        tmp_path,
        {
            "threads": threads_doc([thread_with(valid_comments())], MORE),
            "node": comments_doc([], DONE),
        },
    )
    assert "INCOMPLETE REVIEW DATA" in text
    assert "review threads" in text
    assert not (tmp_path / "findings.md.open.json").exists()
