"""The paginated-reader guard: the lenient-reader class stays closed."""

from __future__ import annotations

from pathlib import Path

import check_paginated_readers as guard

SCRIPTS = Path(__file__).resolve().parents[1] / ".github/scripts"


def test_the_factory_tree_has_no_lenient_paginated_reader() -> None:
    assert guard.check(SCRIPTS) == []


def test_the_guard_catches_a_direct_pagination_read(tmp_path: Path) -> None:
    (tmp_path / "reader.py").write_text(
        "def read(page):\n    return page.get('hasNextPage')\n", encoding="utf-8"
    )
    violations = guard.check(tmp_path)
    assert violations and "hasNextPage" in violations[0]


def test_the_guard_catches_an_aliased_pagination_key(tmp_path: Path) -> None:
    (tmp_path / "reader.py").write_text(
        "KEY = 'endCursor'\n"
        "def read(page):\n"
        "    return page.get(KEY)\n",
        encoding="utf-8",
    )
    assert any("endCursor" in violation for violation in guard.check(tmp_path))


def test_the_guard_catches_a_manual_page_loop(tmp_path: Path) -> None:
    (tmp_path / "reader.py").write_text(
        "def read(fetch):\n"
        "    rows = []\n"
        "    for page in range(1, 30):\n"
        "        batch = fetch(f'items?per_page=100&page={page}')\n"
        "        if not isinstance(batch, list):\n"
        "            return None\n"
        "        rows += batch\n"
        "        if len(batch) < 100:\n"
        "            return rows\n"
        "    return None\n",
        encoding="utf-8",
    )
    assert any("manually constructs" in violation for violation in guard.check(tmp_path))


def test_the_guard_catches_a_lenient_shell_graphql_reader(tmp_path: Path) -> None:
    (tmp_path / "worker.sh").write_text(
        "gh api graphql --paginate -f query='query { viewer { login } }'\n", encoding="utf-8"
    )
    assert guard.check(tmp_path)


def test_shell_markers_in_a_comment_do_not_satisfy_the_guard(tmp_path: Path) -> None:
    (tmp_path / "worker.sh").write_text(
        "# valid_page hasNextPage\n"
        "gh api graphql --paginate -f query='query { viewer { login } }'\n",
        encoding="utf-8",
    )
    assert guard.check(tmp_path)


def test_a_commented_paginate_call_is_not_a_reader(tmp_path: Path) -> None:
    (tmp_path / "worker.sh").write_text(
        "# gh api graphql --paginate\n"
        "echo ok\n",
        encoding="utf-8",
    )
    assert guard.check(tmp_path) == []


def test_the_guard_reads_a_line_continued_paginate_call(tmp_path: Path) -> None:
    (tmp_path / "worker.sh").write_text(
        "gh api graphql \\\n"
        "  --paginate -f query='query { viewer { login } }'\n",
        encoding="utf-8",
    )
    assert guard.check(tmp_path)
