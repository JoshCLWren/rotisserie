"""What a re-aged pull request says: its body, its findings, its commit message."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from factory_merge_linkage import FACTORY_BRANCH, linkage
from factory_review_findings import REJECT, REPAIR, SUMMARY_MARKER_RE
from factory_review_policy import parse_review_marker, trusted_comment_bodies

START = "<!-- rotisserie-re-age-start -->"
END = "<!-- rotisserie-re-age-end -->"
SECTION = re.compile(rf"\n*{START}.*?{END}\n*", re.DOTALL)
MARKER = re.compile(r"<!-- rotisserie-re-age-v1:from-(\d+):opened-(\S+):count-(\d+) -->")
FINDINGS = "### Findings still open"
TRAILER = re.compile(r"^(Co-Authored-By|Model): *(\S.*)$", re.IGNORECASE | re.MULTILINE)
REPAIR_LINE = re.compile(
    r"^[ \t]*Verdict:[ \t]*(?:repair|changes[- ]requested)[ \t]*\.?[ \t]*$",
    re.IGNORECASE | re.MULTILINE,
)
HTML_COMMENT = re.compile(r"<!--.*?(?:-->|\Z)", re.DOTALL)
# A quoted "closes #5" or "@name" must stay a quote: no issue link, no notification.
LIVE = re.compile(r"(#|\bGH-|/(?:issues|pull)/)(?=\d)|(@)(?=\w)", re.IGNORECASE)
INERT = "\u200b"
BODY_LIMIT = 65_536  # GitHub refuses a longer pull request body
CUT = "\n\n(Cut to fit. The old pull request has the rest.)"


def _quote(text: str) -> str:
    text = LIVE.sub(lambda match: match[0] + INERT, HTML_COMMENT.sub("", text))
    return "\n".join(f"> {line}".rstrip() for line in text.strip().splitlines())


def _asks_for_repair(body: str, number: int) -> bool:
    first = body.lstrip().partition("\n")[0]
    semantic = parse_review_marker(first)
    if semantic:
        return int(semantic["pr"]) == number and semantic["verdict"] in (REPAIR, REJECT)
    summary = SUMMARY_MARKER_RE.match(first)
    if summary:
        return int(summary["pr"]) == number and summary["verdict"] in (REPAIR, REJECT)
    return bool(REPAIR_LINE.search(body))


def factory_verdict(
    number: int, reviews: Iterable[Mapping[str, Any]], comments: Iterable[Mapping[str, Any]]
) -> Mapping[str, Any] | None:
    """The newest trusted repair verdict the factory left as a comment or COMMENT review."""
    rows = [
        (str(row.get("submitted_at") or row.get("created_at") or ""), row)
        for row in [*(r for r in reviews if r.get("state") == "COMMENTED"), *comments]
        if trusted_comment_bodies([row]) and _asks_for_repair(str(row.get("body") or ""), number)
    ]
    return max(rows, key=lambda row: row[0])[1] if rows else None


def earlier_findings(body: str) -> str:
    """Findings a previous re-age already carried, ready to carry again."""
    section = SECTION.search(body)
    if not section or FINDINGS not in section[0]:
        return ""
    return section[0].split(FINDINGS, 1)[1].rsplit(END, 1)[0].strip()


def findings_text(wanted: Sequence[Mapping[str, Any]], threads: Sequence[Mapping[str, Any]]) -> str:
    parts = [
        f"[Changes requested]({review.get('html_url')}):\n{_quote(str(review.get('body') or ''))}"
        for review in wanted
    ]
    for thread in threads:
        first = (thread["comments"]["nodes"] or [{}])[0]
        place = f"{thread['path']}:{thread['line']}" if thread.get("line") else thread["path"]
        parts.append(f"[`{place}`]({first.get('url')}):\n{_quote(str(first.get('body') or ''))}")
    return "\n\n".join(parts)


def history(pull: Mapping[str, Any]) -> tuple[str, int]:
    """When the work was first opened, and how often it was re-aged already."""
    found = MARKER.search(str(pull.get("body") or ""))
    return (found[2], int(found[3])) if found else (str(pull["created_at"]), 0)


def build_body(pull: Mapping[str, Any], findings: str) -> str:
    opened, count = history(pull)
    number = pull["number"]
    old = str(pull.get("body") or "")
    body = SECTION.sub("\n\n", old).strip()
    link = linkage(str(pull["head"]["ref"]), old)
    if link.kind == FACTORY_BRANCH:
        # The new branch no longer names the issue, so the body must. It goes
        # outside the section below, which the next re-age replaces.
        body = f"{body}\n\nCloses #{link.issue}.".strip()
    lines = [
        START,
        f"<!-- rotisserie-re-age-v1:from-{number}:opened-{opened}:count-{count + 1} -->",
        "## Re-aged",
        "",
        f"Same change as #{number}, as one commit on current main. First opened "
        f"{opened[:10]}; re-aged {count + 1} time{'s' if count else ''}. "
        "It needs a new review and new checks.",
    ]
    if findings:
        room = BODY_LIMIT - len("\n".join([body, "", *lines, "", FINDINGS, "", "", END])) - 1
        if len(findings) > room:
            findings = findings[: max(0, room - len(CUT))] + CUT
        lines += ["", FINDINGS, "", findings]
    text = "\n".join([body, "", *lines, END]).strip() + "\n"
    if len(text) > BODY_LIMIT:
        raise ValueError("its description is too long to extend; shorten it first")
    return text


def commit_message(pull: Mapping[str, Any], commits: Iterable[Mapping[str, Any]]) -> str:
    """The title plus every co-author and model credit, in one trailer block."""
    people: dict[str, None] = {}
    models: dict[str, None] = {}
    for entry in commits:
        commit = entry["commit"]
        # A merge may resolve conflicts in PR-specific code. Preserve explicit
        # model credits even for a main sync: an unknown merge author is not
        # invented, and the caller never walks upstream main history.
        is_merge = len(entry.get("parents") or []) > 1
        author = commit.get("author") or {}
        if not is_merge and author.get("name") and author.get("email"):
            people[f"Co-Authored-By: {author['name']} <{author['email']}>"] = None
        for name, value in TRAILER.findall(str(commit.get("message") or "")):
            if name.lower() == "model":
                models[f"Model: {value.strip()}"] = None
            elif not is_merge:
                people[f"Co-Authored-By: {value.strip()}"] = None
    credits = [*people, *models]
    text = f"{pull['title']}\n\nRe-aged from #{pull['number']}."
    return text + ("\n\n" + "\n".join(credits) if credits else "") + "\n"
