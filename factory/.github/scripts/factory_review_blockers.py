#!/usr/bin/env python3
"""Non-line review blockers: scope, acceptance and branch findings.

A normal finding anchors to a line on the head diff. Some blockers have no
line: the PR is on the wrong branch, a bot-owned artifact is missing, the diff
is test-only, or an issue criterion is unmet. They still decide the review, and
they must not be forced onto an unrelated line or silently dropped into an
approval.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

MAX_BLOCKERS = 25
MAX_BODY = 1500
REASONS = (
    "scope-mismatch",
    "missing-artifact",
    "test-only-diff",
    "wrong-branch",
    "acceptance-unmet",
    "evidence-missing",
    "other",
)


@dataclass(frozen=True)
class Blocker:
    """A blocking review finding that does not need a line on the head diff."""

    reason: str
    body: str
    fix: str = ""
    path: str | None = None

    def location(self) -> str:
        return self.path or self.reason

    def to_dict(self) -> dict[str, Any]:
        return {"reason": self.reason, "body": self.body, "fix": self.fix, "path": self.path}


def clean(text: str) -> str:
    """Untrusted model prose made safe to post as the factory."""
    text = text.replace("<!--", "").replace("-->", "").replace("@", "@\u200b").strip()
    return text if len(text) <= MAX_BODY else text[: MAX_BODY - 3].rstrip() + "..."


def parse(items: Sequence[object]) -> tuple[list[Blocker], list[tuple[str, str]]]:
    """Return valid blockers and ``(location, reason)`` drops for the invalid ones."""
    valid: list[Blocker] = []
    dropped: list[tuple[str, str]] = []
    for number, item in enumerate(items, start=1):
        if number > MAX_BLOCKERS:
            dropped.append((f"blocker {number}", f"more than {MAX_BLOCKERS} blockers"))
            continue
        if not isinstance(item, Mapping):
            dropped.append((f"blocker {number}", "blocker is not an object"))
            continue
        reason = item.get("reason")
        where = f"blocker {reason if isinstance(reason, str) else number}"
        if not isinstance(reason, str):
            # A missing or non-string reason is still an explained blocker; the
            # explanation check below drops it only when nothing explains it.
            reason = ""
        body = item.get("body")
        fix = item.get("fix")
        body_text = body.strip() if isinstance(body, str) else ""
        if reason not in REASONS:
            # A free-text reason is still an explained blocker. Dropping it turned
            # a FACTORY_GATE_BLOCKED record into an approval with nothing to
            # approve, so every such review ended with no verdict (Dec 8).
            if reason.strip() and body_text:
                body_text = f"{reason.strip()}: {body_text}"
            reason = "other"
        fix_text = fix.strip() if isinstance(fix, str) else ""
        if not body_text and not fix_text:
            dropped.append((where, "no explanation"))
            continue
        path = item.get("path")
        if path is not None and (not isinstance(path, str) or not path):
            dropped.append((where, "path must be a non-empty string"))
            continue
        blocker = Blocker(
            reason=reason,
            body=clean(body_text or fix_text),
            fix=clean(fix_text),
            path=path if isinstance(path, str) else None,
        )
        if blocker not in valid:
            valid.append(blocker)
    return valid, dropped


def from_finding(item: Mapping[str, Any]) -> Blocker | None:
    """An un-anchorable blocking line finding kept as a non-line blocker, or None."""
    path = item.get("path")
    explained = {"body": item.get("body"), "fix": item.get("fix"), "reason": "other"}
    parsed, _ = parse([{**explained, "path": path if isinstance(path, str) and path else None}])
    return parsed[0] if parsed else None


def summary_lines(blockers: Sequence[Blocker]) -> list[str]:
    """Review-body lines for non-line blockers."""
    if not blockers:
        return []
    lines = ["", f"**Blocking scope/acceptance findings ({len(blockers)}):**"]
    for blocker in blockers:
        where = f" `{blocker.path}`" if blocker.path else ""
        fix = f" Fix: {blocker.fix}" if blocker.fix else ""
        lines.append(f"- **{blocker.reason}**{where}: {blocker.body}{fix}")
    return lines


def handoff_lines(blockers: Sequence[Blocker]) -> list[str]:
    """Repair handoff rows for non-line blockers."""
    return [
        f"- [blocking:{blocker.reason}] {blocker.location()}: {blocker.body}"
        + (f" Fix: {blocker.fix}" if blocker.fix else "")
        for blocker in blockers
    ]


def mission() -> str:
    """The reviewer output contract for non-line blockers."""
    return (
        "A blocker that has no line on the changed diff (wrong branch, missing bot-owned "
        "artifact, test-only diff, or an unmet issue criterion) goes in the optional blockers "
        "list instead of a fake line anchor: "
        '{"reason":"scope-mismatch","body":"what blocks","fix":"what must change",'
        '"path":"optional changed file"}. reason is one of scope-mismatch, missing-artifact, '
        "test-only-diff, wrong-branch, acceptance-unmet, evidence-missing, other. A record may "
        "have blockers without line findings. "
    )
