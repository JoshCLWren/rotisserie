"""Parse PR issue references once; acceptance and closure select different authority."""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from pathlib import Path

# The runtime overlay places the native parser in the adopter's scripts/.
# Trusted staging and installed packages already expose it on sys.path.
_here = Path(__file__).resolve().parent
if _here.name == "scripts" and _here.parent.name == ".github":
    _overlay_scripts = _here.parent.parent / "scripts"
    if (_overlay_scripts / "_rotisserie_native.abi3.so").is_file():
        sys.path.insert(0, str(_overlay_scripts))
import _rotisserie_native as native  # noqa: E402


BRANCH = re.compile(r"^factory/\d+-(\d+)-")
# Non-closing review grants are declarations, not incidental mentions in prose.
HANDOFF = re.compile(
    r"(?i)(?:(?P<part>part[ \t]+of)|related(?:[ \t]+to)?)(?:[ \t]+|[ \t]*:[ \t]*)#(?P<n>\d+)"
    r"(?(part)(?:[ \t]+and[ \t]+governed[ \t]+by[ \t]+#\d+)?)"
    r"[.;!]?"
)
SINGLE_LINK = re.compile(r"[\w]+[ \t]*:?[ \t]*#\d+[.;!]?")


def branch_issue(branch: str | None) -> int | None:
    match = BRANCH.match(branch or "")
    return int(match[1]) if match else None


def reference_only(line: str) -> bool:
    """A link declaration is metadata, never a product acceptance criterion."""
    line = line.strip()
    return bool(
        re.fullmatch(r"#\d+[.;!]?", line)
        or HANDOFF.fullmatch(line)
        or (SINGLE_LINK.fullmatch(line) and native.explicit_closing_issue(line) is not None)
    )


@dataclass(frozen=True)
class References:
    closing: int | None
    review_closing: int | None
    partial: tuple[int, ...]
    nonclosing: frozenset[int]

    def review_target(self, branch: str | None) -> tuple[int | None, bool]:
        owned = branch_issue(branch)
        if owned is not None:
            return owned, self.review_closing is None and owned in self.partial
        if self.review_closing is not None:
            return self.review_closing, False
        return (self.partial[0], True) if self.partial else (None, False)


def parse(body: str | None) -> References:
    """Related links give context only; negated/partial references cannot close issues."""
    text = body or ""
    partial: list[int] = []
    related: set[int] = set()
    rest: list[str] = []
    for line in text.splitlines():
        match = HANDOFF.fullmatch(line.strip())
        if not match:
            rest.append(line)
        elif match["part"]:
            partial.append(int(match["n"]))
        else:
            related.add(int(match["n"]))

    # Ignore standalone handoffs only for the strict review target. An explicit
    # closing claim requires full evidence even if a second line disclaims it.
    closing = native.explicit_closing_issue(text)
    review_closing = native.explicit_closing_issue("\n".join(rest)) if partial else closing
    denied = native.nonclosing_issue_numbers(text) | set(partial)
    return References(
        None if closing in denied else closing,
        review_closing,
        tuple(partial),
        frozenset(denied | related),
    )
