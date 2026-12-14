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


def test_the_guard_catches_a_lenient_shell_graphql_reader(tmp_path: Path) -> None:
    (tmp_path / "worker.sh").write_text(
        "gh api graphql --paginate -f query='query { viewer { login } }'\n", encoding="utf-8"
    )
    assert guard.check(tmp_path)
