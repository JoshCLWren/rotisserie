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


def prose(body: str) -> str:
    """Ignore fenced examples, including unterminated code fences."""
    fence = ""
    lines: list[str] = []
    for line in body.splitlines(keepends=True):
        match = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line)
        if fence:
            if match and match.group(1).startswith(fence) and not match.group(2).strip():
                fence = ""
            lines.append("\n")
        elif match:
            fence = match.group(1)
            lines.append("\n")
        else:
            lines.append(line)
    return "".join(lines)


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
    starts = body.count(START)
    ends = body.count(END)
    if starts == ends == 0:
        separator = "" if not body else newline if body.endswith(newline) else newline * 2
        return body + separator + block + newline
    visible = prose(body)
    if starts != 1 or ends != 1 or visible.count(START) != 1 or visible.count(END) != 1:
        raise ValueError("Ambiguous epic children block markers; no preview produced")
    first, last = body.index(START), body.index(END)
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
