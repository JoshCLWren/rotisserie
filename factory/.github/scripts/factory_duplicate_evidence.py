"""Decide whether two live implementations compete, not merely whether they share an issue.

A filename, operation name, acceptance ID or GitHub login alone proves nothing.
Use complete patch evidence on the same merge base. For different implementation
bytes also require the same acceptance scope, operation, replacement sites and
changed executable test evidence. An ambiguous match is not a park.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from factory_acceptance_criteria import requirements

SHA = re.compile(r"[0-9a-f]{40}")
CRITERION = re.compile(r"\bA([1-9]\d*)\b")
OPERATION = re.compile(r"""["']?operation_?[Ii]d["']?\s*[:=]\s*["']([\w.-]+)["']""")
HUNK = re.compile(r"^@@ -(\d+)(?:,\d+)? \+\d+(?:,\d+)? @@")
TEST = re.compile(r"(?:^|/)(?:tests?/|test_[^/]+$)|(?:\.test|\.spec)\.")
ASSERT = re.compile(r"\b(?:assert\w*|expect)\s*[!( ]")
PART = re.compile(r"(?im)^\s*part\s+of\b")
# The compare endpoint paginates files and never returns more than this many.
COMPARE_PAGE = 100
COMPARE_FILES = 300


@dataclass(frozen=True)
class Delta:
    path: str
    status: str
    blob: str
    patch: str
    previous: str

    def changes(self) -> tuple[tuple[int, str], ...]:
        """Anchor each changed line to the shared original source."""
        position = -1
        result = []
        for line in self.patch.splitlines():
            if match := HUNK.match(line):
                position = int(match[1])
            elif line.startswith(("+", "-")):
                result.append((position, line))
                position += int(line.startswith("-"))
            elif line.startswith(" "):
                position += 1
        return tuple(result)


@dataclass(frozen=True)
class Scope:
    base: str
    partial: bool
    criteria: frozenset[str]
    files: tuple[Delta, ...]


def comparison(read: Callable[[str], object], base: str, head: str) -> object:
    """The complete file diff between two revisions, or None when it is not proof.

    One compare page is not the whole diff: GitHub paginates ``files`` and caps
    them at 300. Read every page and refuse a diff that reaches the cap, so a
    sampled subset can never pass for complete evidence.
    """
    if not (isinstance(base, str) and SHA.fullmatch(base)
            and isinstance(head, str) and SHA.fullmatch(head)):
        return None
    merged: dict[str, object] | None = None
    files: list[object] = []
    page = 1
    while page <= COMPARE_FILES // COMPARE_PAGE:
        data = read(f"compare/{base}...{head}?per_page={COMPARE_PAGE}&page={page}")
        if not isinstance(data, Mapping):
            return None
        rows = data.get("files")
        if not isinstance(rows, list):
            return None
        if merged is None:
            merged = dict(data)
        files.extend(rows)
        if len(rows) < COMPARE_PAGE:
            break
        page += 1
    else:
        # Every allowed page was full: the endpoint may have truncated the diff.
        return None
    if merged is None or len(files) >= COMPARE_FILES:
        return None
    merged["files"] = files
    return merged


def _changes(comparison: object) -> tuple[str, tuple[Delta, ...]] | None:
    if not isinstance(comparison, Mapping):
        return None
    ancestor = comparison.get("merge_base_commit")
    base = ancestor.get("sha") if isinstance(ancestor, Mapping) else None
    rows = comparison.get("files")
    # The compare endpoint caps file results at 300. Never judge a truncated diff.
    if not isinstance(base, str) or not SHA.fullmatch(base) or not isinstance(rows, list):
        return None
    if not 0 < len(rows) < COMPARE_FILES:
        return None
    files = []
    for row in rows:
        if not isinstance(row, Mapping):
            return None
        path, patch, blob, status = (row.get(k) for k in ("filename", "patch", "sha", "status"))
        if not (isinstance(path, str) and path and isinstance(blob, str) and SHA.fullmatch(blob)
                and isinstance(patch, str) and HUNK.match(patch) and status in {"modified", "added", "removed"}):
            return None
        lines = patch.splitlines()
        if (sum(line.startswith("+") for line in lines) != row.get("additions")
                or sum(line.startswith("-") for line in lines) != row.get("deletions")):
            return None
        files.append(Delta(path, status, blob, patch, str(row.get("previous_filename", ""))))
    return base, tuple(sorted(files, key=lambda f: f.path))


def independent_edits(one: object, other: object) -> bool:
    """Pre-publication evidence for allowing another checkpoint beside a partial PR."""
    left, right = _changes(one), _changes(other)
    if left is None or right is None or left[0] != right[0]:
        return False

    def operations(files: tuple[Delta, ...]) -> set[str]:
        return {op for f in files for _, line in f.changes() for op in OPERATION.findall(line)}

    if operations(left[1]) & operations(right[1]):
        return False
    by_path = {f.path: f for f in left[1]}
    for b in right[1]:
        a = by_path.get(b.path)
        if a is not None:
            if a.status != "modified" or b.status != "modified":
                return False
            if {i for i, _ in a.changes()} & {i for i, _ in b.changes()}:
                return False
    return True


def scope(body: str, issue_body: str, comparison: object) -> Scope | None:
    diff = _changes(comparison)
    if diff is None:
        return None
    try:
        criteria = requirements(issue_body)
    except ValueError:
        return None
    ids = {int(number) for number in CRITERION.findall(body)}
    if any(i > len(criteria) for i in ids):
        return None
    # Explicit A-numbers and verbatim acceptance bullets resolve to the same
    # authoritative issue text. Do not guess scope from similar keywords.
    named = {criteria[i - 1] for i in ids}
    lines = {line.strip().removeprefix("- ").removeprefix("[x] ").strip() for line in body.splitlines()}
    named.update(item for item in criteria if item.partition(": ")[2] in lines)
    return Scope(diff[0], bool(PART.search(body)), frozenset(named), diff[1])


def competes(left: Scope, right: Scope) -> bool:
    if (left.base, left.partial, left.criteria) != (right.base, right.partial, right.criteria):
        return False
    if tuple(f.path for f in left.files) != tuple(f.path for f in right.files):
        return False
    if left.partial and not left.criteria:
        return False
    if left.files == right.files:
        return True
    # Different implementations can replace the very same behavior. Require all
    # divergent hunks to replace the same original lines; different additions
    # to one handler (or one generated snapshot) are not sufficient.
    if not left.criteria:
        return False
    operations: set[str] = set()
    test_witness = False
    replacement = False
    for a, b in zip(left.files, right.files, strict=True):
        if a.status != b.status:
            return False
        x, y = a.changes(), b.changes()
        op_x = {m for _, ln in x for m in OPERATION.findall(ln)}
        op_y = {m for _, ln in y for m in OPERATION.findall(ln)}
        if op_x != op_y:
            return False
        operations.update(op_x)
        if TEST.search(a.path):
            if a != b:
                return False
            test_witness |= any(ln.startswith("+") and ASSERT.search(ln) for _, ln in x)
        elif a != b:
            if a.status != "modified":
                return False
            old = [(i, ln) for i, ln in x if ln.startswith("-")]
            if not old or old != [(i, ln) for i, ln in y if ln.startswith("-")]:
                return False
            sites = {i for i, _ in old} | {i + 1 for i, _ in old}
            if any(i not in sites for i, ln in (*x, *y) if ln.startswith("+")):
                return False
            replacement = True
    return bool(replacement and operations and test_witness)
