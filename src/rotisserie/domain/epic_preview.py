"""Deterministic preview of just the fenced epic children block."""

from __future__ import annotations

import html
import re
from collections import defaultdict
from dataclasses import dataclass

START = "<!-- baste-epic-children -->"
END = "<!-- /baste-epic-children -->"


@dataclass(frozen=True)
class Child:
    number: int
    closed: bool
    phase: str
    dependencies: tuple[int, ...]


def _scan(body: str) -> tuple[str, bool, bool]:
    """Mask code without changing offsets; report open fences and fenced markers."""
    fence = ""
    fenced_marker = False
    lines: list[str] = []
    for line in body.splitlines(keepends=True):
        match = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line)
        fenced = bool(fence) or match is not None
        if fence:
            if match and match.group(1).startswith(fence) and not match.group(2).strip():
                fence = ""
        elif match:
            fence = match.group(1)
        if fenced:
            fenced_marker |= START in line or END in line
        if fenced or line.expandtabs(4).startswith("    "):
            lines.append("".join(char if char in "\r\n" else " " for char in line))
        else:
            lines.append(line)
    return "".join(lines), bool(fence), fenced_marker


def prose(body: str) -> str:
    """Ignore fenced and indented code examples."""
    return _scan(body)[0]


def render(body: str, children: list[Child]) -> str:
    """Only the owned block may be replaced; ambiguous markers fail closed."""
    groups: dict[str, list[Child]] = defaultdict(list)
    for child in children:
        groups[child.phase].append(child)
    lines = [START]
    for phase, group in sorted(groups.items(), key=lambda pair: (pair[0].casefold(), pair[0])):
        lines.extend(("", "### " + html.escape(" ".join(phase.split()))))
        for child in sorted(group, key=lambda item: item.number):
            deps = ", ".join(f"#{n}" for n in sorted(set(child.dependencies)))
            suffix = f" (depends on: {deps})" if deps else ""
            lines.append(f"- [{'x' if child.closed else ' '}] #{child.number}{suffix}")
    lines.append(END)
    newline = "\r\n" if "\r\n" in body else "\n"
    block = newline.join(lines)
    visible, open_fence, fenced_marker = _scan(body)
    if open_fence:
        raise ValueError("Unterminated code fence; no epic preview produced")
    if fenced_marker:
        raise ValueError("Ambiguous epic children block markers; no preview produced")
    starts = visible.count(START)
    ends = visible.count(END)
    if starts == ends == 0:
        separator = "" if not body else newline if body.endswith(newline) else newline * 2
        return body + separator + block + newline
    if starts != 1 or ends != 1:
        raise ValueError("Ambiguous epic children block markers; no preview produced")
    first, last = visible.index(START), visible.index(END)
    if last <= first:
        raise ValueError("Reversed epic children block markers; no preview produced")
    # A marker embedded in prose or code is not an owned standalone fence.
    for index, marker in ((first, START), (last, END)):
        before = body.rfind("\n", 0, index) + 1
        after = body.find("\n", index + len(marker))
        if (
            body[before:index].strip()
            or body[index + len(marker) : after if after >= 0 else None].strip()
        ):
            raise ValueError("Epic marker must be on its own line")
    return body[:first] + block + body[last + len(END) :]
