#!/usr/bin/env python3
"""Fail when a paged reader parses pagination without the one strict helper.

Every authorization-bearing history reader (carry, controller, merge gate,
self-heal, fork, shell) must prove completeness through
``factory_review_exclusion``: ``strict_graphql_connection`` /
``paged_graphql_records`` for GraphQL connections, ``paged_records`` /
``paged_records_until`` / ``records_from_slurp_pages`` /
``search_records_from_slurp_pages`` for REST and slurp pages. Reading
``pageInfo`` / ``hasNextPage`` / ``endCursor`` directly is how a reader silently
treats an unreadable page as the end of history; this AST check makes that
impossible to reintroduce in Python production code.

Three evasions are closed here in addition to a literal key read:

* **Aliased keys** - a name bound to a pagination key and then used as a
  ``.get(...)`` argument or subscript is resolved one hop.
* **Manual page construction** - a loop that builds ``?page=N`` URLs and
  accumulates rows is a hand-rolled history reader; it must use the strict
  helper instead.
* **Shell comments** - the shell check runs on code with comments removed, so
  a ``valid_page`` / ``hasNextPage`` marker that only appears in a comment
  cannot satisfy it.

Shell cannot import the helper, so a shell file that paginates GraphQL must
carry its own proven-page validator (``valid_page`` plus a terminal
``hasNextPage`` check) or delegate to Python. Tests, the helper module itself,
and this checker are exempt.

Run: ``python3 check_paginated_readers.py [root]``.
"""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

AUTHORITY = "factory_review_exclusion.py"
CHECKER = Path(__file__).name
PAGINATION_KEYS = frozenset({"pageInfo", "hasNextPage", "endCursor"})
SHELL_MARKERS = ("valid_page", "hasNextPage")
PAGE_QUERY_RE = re.compile(r"[?&]page=")
ACCUMULATORS = frozenset({"append", "extend", "insert"})


def _key(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _alias_names(tree: ast.AST) -> dict[str, str]:
    """Names bound to a pagination key literal, e.g. ``KEY = "hasNextPage"``."""
    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Assign, ast.AnnAssign)) or node.value is None:
            continue
        key = _key(node.value)
        if key not in PAGINATION_KEYS:
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        for target in targets:
            if isinstance(target, ast.Name):
                aliases[target.id] = key
    return aliases


def _resolved_key(node: ast.AST, aliases: dict[str, str]) -> str | None:
    literal = _key(node)
    if literal is not None:
        return literal
    if isinstance(node, ast.Name):
        return aliases.get(node.id)
    return None


def _string_pieces(node: ast.AST) -> list[str]:
    """Every constant piece of a string literal or f-string under ``node``."""
    pieces: list[str] = []
    for sub in ast.walk(node):
        if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
            pieces.append(sub.value)
        elif isinstance(sub, ast.JoinedStr):
            pieces.extend(
                value.value
                for value in sub.values
                if isinstance(value, ast.Constant) and isinstance(value.value, str)
            )
    return pieces


def _constructs_page(node: ast.AST) -> bool:
    return any(PAGE_QUERY_RE.search(piece) for piece in _string_pieces(node))


def _accumulates(body: list[ast.stmt]) -> bool:
    for node in ast.walk(ast.Module(body=body, type_ignores=[])):
        if isinstance(node, ast.AugAssign) and isinstance(node.op, ast.Add):
            return True
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in ACCUMULATORS
        ):
            return True
    return False


def _python_violations(path: Path) -> list[str]:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except SyntaxError as exc:  # a file CI cannot parse is not a pass
        return [f"{path}: unreadable Python: {exc}"]
    found: list[str] = []
    aliases = _alias_names(tree)
    for node in ast.walk(tree):
        key: str | None = None
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr == "get" and node.args:
                key = _resolved_key(node.args[0], aliases)
        elif isinstance(node, ast.Subscript):
            key = _resolved_key(node.slice, aliases)
        if key in PAGINATION_KEYS:
            found.append(
                f"{path}:{getattr(node, 'lineno', '?')}: reads pagination key {key!r} "
                "directly; use factory_review_exclusion's strict helper"
            )
    for node in ast.walk(tree):
        if isinstance(node, (ast.For, ast.AsyncFor, ast.While)):
            if _constructs_page(node) and _accumulates(node.body):
                found.append(
                    f"{path}:{node.lineno}: manually constructs ?page= URLs in a "
                    "history loop; use factory_review_exclusion's strict helper"
                )
    return found


def _shell_code(text: str) -> str:
    """``text`` with comments and line continuations removed.

    ``#`` starts a comment only at the start of a word, so ``${var#prefix}`` and
    ``foo#bar`` survive. Quotes are tracked so a ``#`` inside a string is not a
    comment. This is a heuristic, but it is the difference between reading the
    markers from code and reading them from a comment.
    """
    text = text.replace("\\\n", " ")
    lines: list[str] = []
    for line in text.splitlines():
        out: list[str] = []
        quote: str | None = None
        escaped = False
        for char in line:
            if escaped:
                out.append(char)
                escaped = False
            elif char == "\\" and quote != "'":
                out.append(char)
                escaped = True
            elif quote is not None:
                out.append(char)
                if char == quote:
                    quote = None
            elif char in ("'", '"'):
                quote = char
                out.append(char)
            elif char == "#" and (not out or out[-1] in " \t;&|()"):
                break
            else:
                out.append(char)
        lines.append("".join(out))
    return "\n".join(lines)


def _shell_violations(path: Path) -> list[str]:
    # Collapse horizontal whitespace so a line-continued command reads as one,
    # but keep newlines: two separate commands are not one paginated call.
    text = re.sub(
        r"[ \t]+", " ", _shell_code(path.read_text(encoding="utf-8", errors="replace"))
    )
    if "graphql --paginate" not in text:
        return []
    missing = [marker for marker in SHELL_MARKERS if marker not in text]
    if missing:
        return [
            f"{path}: paginates GraphQL without a strict page validator "
            f"(missing {', '.join(missing)} in code); delegate to the Python helper"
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
