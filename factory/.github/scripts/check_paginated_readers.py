#!/usr/bin/env python3
"""Fail when a paged reader parses pagination without the one strict helper.

Every authorization-bearing history reader (carry, controller, merge gate,
self-heal, fork, shell) must prove completeness through
``factory_review_exclusion``: ``strict_graphql_connection`` /
``paged_graphql_records`` for GraphQL connections, ``paged_records`` /
``records_from_slurp_pages`` / ``search_records_from_slurp_pages`` for REST and
slurp pages. Reading ``pageInfo`` / ``hasNextPage`` / ``endCursor`` directly is
how a reader silently treats an unreadable page as the end of history; this AST
check makes that impossible to reintroduce in Python production code.

Shell cannot import the helper, so a shell file that paginates GraphQL must
carry its own proven-page validator (``valid_page`` plus a terminal
``hasNextPage`` check) or delegate to Python. Tests, the helper module itself,
and this checker are exempt.

Run: ``python3 check_paginated_readers.py [root]``.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

AUTHORITY = "factory_review_exclusion.py"
CHECKER = Path(__file__).name
PAGINATION_KEYS = frozenset({"pageInfo", "hasNextPage", "endCursor"})
SHELL_MARKERS = ("valid_page", "hasNextPage")


def _key(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _python_violations(path: Path) -> list[str]:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except SyntaxError as exc:  # a file CI cannot parse is not a pass
        return [f"{path}: unreadable Python: {exc}"]
    found: list[str] = []
    for node in ast.walk(tree):
        key: str | None = None
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr == "get" and node.args:
                key = _key(node.args[0])
        elif isinstance(node, ast.Subscript):
            key = _key(node.slice)
        if key in PAGINATION_KEYS:
            found.append(
                f"{path}:{getattr(node, 'lineno', '?')}: reads pagination key {key!r} "
                "directly; use factory_review_exclusion's strict helper"
            )
    return found


def _shell_violations(path: Path) -> list[str]:
    text = path.read_text(encoding="utf-8", errors="replace")
    if "graphql --paginate" not in text:
        return []
    missing = [marker for marker in SHELL_MARKERS if marker not in text]
    if missing:
        return [
            f"{path}: paginates GraphQL without a strict page validator "
            f"(missing {', '.join(missing)}); delegate to the Python helper"
        ]
    return []


def check(root: Path) -> list[str]:
    """Return every violation under ``root``, sorted for stable output."""
    violations: list[str] = []
    for path in sorted(root.rglob("*.py")):
        if path.name.startswith("test_") or path.name in {AUTHORITY, CHECKER}:
            continue
        violations += _python_violations(path)
    for path in sorted(root.rglob("*.sh")):
        violations += _shell_violations(path)
    return violations


def main(argv: list[str]) -> int:
    root = Path(argv[1]) if len(argv) > 1 else Path(__file__).resolve().parent
    violations = check(root)
    for violation in violations:
        print(violation, file=sys.stderr)
    if violations:
        print(f"{len(violations)} lenient paginated reader(s) found", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
