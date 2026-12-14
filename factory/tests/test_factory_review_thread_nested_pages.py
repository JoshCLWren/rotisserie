"""The unresolved-thread count proves nested comment pages too."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / ".github/scripts/factory-review-findings.sh"
DONE = {"hasNextPage": False, "endCursor": None}


def threads_doc(nodes: list[dict[str, object]]) -> str:
    connection = {"nodes": nodes, "pageInfo": DONE}
    return json.dumps({"data": {"repository": {"pullRequest": {"reviewThreads": connection}}}})


def count(tmp_path: Path, pages: str) -> subprocess.CompletedProcess[str]:
    payload = tmp_path / "count.json"
    payload.write_text(pages)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(f'#!/usr/bin/env bash\ncat {payload}\n')
    gh.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "GITHUB_REPOSITORY": "acme/widgets",
    }
    return subprocess.run(
        ["bash", "-c", f"set -Eeuo pipefail; source {HELPER}; factory_count_unresolved_review_threads 42"],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
        env=env,
    )


def test_a_bot_first_comment_with_later_comments_is_still_unresolved(tmp_path: Path) -> None:
    """A first:1 page never proves the bot's comment was the only one."""
    nodes = [
        {
            "isResolved": False,
            "comments": {
                "totalCount": 2,
                "pageInfo": {"hasNextPage": True, "endCursor": "c"},
                "nodes": [{"author": {"login": "coderabbitai[bot]"}}],
            },
        },
        {
            "isResolved": False,
            "comments": {
                "totalCount": 1,
                "pageInfo": DONE,
                "nodes": [{"author": {"login": "coderabbitai[bot]"}}],
            },
        },
    ]
    result = count(tmp_path, threads_doc(nodes))
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "1"


def test_a_malformed_nested_comment_page_fails_closed(tmp_path: Path) -> None:
    nodes = [{"isResolved": False, "comments": {"nodes": [{"author": {"login": "human"}}]}}]
    result = count(tmp_path, threads_doc(nodes))
    assert result.returncode != 0
    assert result.stdout.strip() == ""
