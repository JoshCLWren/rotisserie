#!/usr/bin/env python3
"""The trusted controller's line-anchored review step.

It reads the reviewer's findings record from the trusted log, validates it
against the exact head's diff, decides the verdict, posts the valid findings as
one PR review with inline comments anchored by path, line and side, verifies
each anchor, and resolves the factory's own threads that the new review
replaces. ``ctl`` is the loaded review controller, so GitHub calls share its
token, repository and redaction.
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import factory_review_exclusion as exclusion  # noqa: E402
import factory_review_findings as findings  # noqa: E402

LINE_VERDICTS = frozenset({findings.APPROVE, findings.REPAIR, findings.REJECT})
FAILURE_STATUSES = frozenset(
    {
        "review-findings-missing",
        "review-diff-unavailable",
        "review-findings-post-failed",
        "review-findings-dropped-blocking",
    }
)
THREADS = (
    "query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name){"
    "pullRequest(number:$number){reviewThreads(first:100){pageInfo{hasNextPage endCursor} nodes{id "
    "isResolved comments(first:1){pageInfo{hasNextPage endCursor} "
    "nodes{body author{login __typename}}}}}}}}"
)
RESOLVE = "mutation($thread:ID!){resolveReviewThread(input:{threadId:$thread}){thread{id}}}"
BLOCKED_MARKER = "FACTORY_GATE_BLOCKED"
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
FENCE_RE = re.compile(r"^\s*(```+|~~~+)")
GATE_RE = re.compile(
    r"^(?:\*\*|__|`)?FACTORY_GATE_(?:READY|BLOCKED|NOT_READY|REJECT)(?:\*\*|__|`)?$"
)


def gate_markers(text: str) -> list[str]:
    """Terminal gate markers, following factory-semantic-verdict.sh's extractor.

    A marker is a bare line, optionally wrapped in ``**``, ``__`` or backticks.
    Lines inside a paired code fence are examples, not verdicts; an unpaired
    fence opener is literal text and never hides a later marker.
    """
    lines = [ANSI_RE.sub("", line).strip() for line in text.splitlines()]
    paired = [False] * len(lines)
    stack: list[tuple[str, int]] = []
    for index, line in enumerate(lines):
        match = FENCE_RE.match(line)
        if match is None:
            continue
        mark = match.group(1)[0]
        if stack and stack[-1][0] == mark:
            start = stack.pop()[1]
            for position in range(start, index + 1):
                paired[position] = True
        elif not any(mark == item[0] for item in stack):
            stack.append((mark, index))
    return [
        stripped
        for index, line in enumerate(lines)
        if not paired[index] and GATE_RE.fullmatch(stripped := line.strip("*_`").strip())
    ]


@dataclass(frozen=True)
class Outcome:
    """``verdict`` is approve, repair, reject or failed; ``status`` names a failure."""

    verdict: str
    review: findings.Review = field(default_factory=lambda: findings.Review(parsed=False))
    status: str = ""
    note: str = ""

    @property
    def handoff(self) -> str:
        return findings.handoff_text(self.review)


def head_files(ctl: Any, pr: int) -> list[dict[str, Any]]:
    pages = ctl.gh_json(
        ["api", "--paginate", "--slurp", f"repos/{ctl.REPO}/pulls/{pr}/files?per_page=100"]
    )
    return exclusion.records_from_slurp_pages(pages)


def post(
    ctl: Any, *, pr: int, head: str, reviewer: str, verdict: str, review: findings.Review
) -> str:
    """Post the review; return a problem, or "" when every comment is anchored."""
    payload = findings.review_payload(
        pr=pr, head=head, reviewer=reviewer, verdict=verdict, review=review
    )
    payload["body"] = ctl.redact_review_text(payload["body"])
    for comment in payload["comments"]:
        comment["body"] = ctl.redact_review_text(comment["body"])
    created = ctl.json_object(
        ctl.gh_json(
            ["api", "--method", "POST", f"repos/{ctl.REPO}/pulls/{pr}/reviews", "--input", "-"],
            input_json=payload,
        )
    )
    review_id = created.get("id") if created else None
    if not review_id:
        return "GitHub did not return the posted review"
    if not payload["comments"]:
        return ""
    rows = exclusion.records_from_slurp_pages(
        ctl.gh_json(
            ["api", "--paginate", "--slurp", f"repos/{ctl.REPO}/pulls/{pr}/comments?per_page=100"]
        )
    )
    mine = [row for row in rows if row.get("pull_request_review_id") == review_id]
    missing = findings.unanchored(mine, payload["comments"])
    return f"inline comments not anchored to their line: {', '.join(missing)}" if missing else ""


def superseded(ctl: Any, *, pr: int, head: str, verdict: str) -> list[str]:
    """Read before posting, so an unreadable thread list never leaves a duplicate review."""
    owner, name = ctl.REPO.split("/", 1)
    raw = ctl.json_object(
        ctl.gh_json(
            [
                "api",
                "graphql",
                "-F",
                f"owner={owner}",
                "-F",
                f"name={name}",
                "-F",
                f"number={pr}",
                "-f",
                f"query={THREADS}",
            ]
        )
    )
    outer = raw.get("data") if isinstance(raw, dict) else None
    repository = outer.get("repository") if isinstance(outer, dict) else None
    pull_request = repository.get("pullRequest") if isinstance(repository, dict) else None
    threads = pull_request.get("reviewThreads") if isinstance(pull_request, dict) else None
    # One strict paged-history helper: missing nodes/pageInfo, a
    # non-boolean hasNextPage, or an oversized page raises RuntimeError
    # (the caller fails the review run closed) instead of reading the
    # thread list as empty and posting a duplicate review.
    nodes, has_next, _cursor = exclusion.strict_graphql_connection(
        threads, "review threads", error=RuntimeError
    )
    if has_next:
        raise RuntimeError("review threads were only partially read")
    # Each thread's nested comments(first:1) connection is proven the same
    # way, recursively: missing nodes/pageInfo, a non-boolean or
    # cursor-less hasNextPage, or an oversized page raises instead of
    # hiding a factory thread behind a defaulted empty read. hasNextPage
    # true WITH a cursor is accepted here — the decision reads only the
    # first comment, whose identity a later page cannot change.
    for node in nodes:
        exclusion.strict_graphql_connection(
            node.get("comments"), "review thread comments", error=RuntimeError
        )
    return findings.superseded_threads(nodes, pr=pr, head=head, verdict=verdict)


def run(
    ctl: Any, *, pr: int, head: str, worker: str, verdict: str, review_log: str | None
) -> Outcome:
    """Decide and publish one review. The submitted verdict only says whether the
    model printed REJECT, or the wrapper downgraded an approval to repair."""
    text = ctl.trusted_review_log(review_log, worker=worker)
    record, error = findings.parse_record(text, head=head)
    if record is None:
        return Outcome(
            findings.FAILED,
            status="review-findings-missing",
            note=f"Review run failed: {error}. A review must print one {findings.PREFIX} "
            "record; the head returns to review.",
        )
    try:
        files = head_files(ctl, pr)
    except RuntimeError as exc:
        detail = ctl.redact_review_text(str(exc))[-300:]
        return Outcome(
            findings.FAILED,
            status="review-diff-unavailable",
            note=f"Head diff unreadable: {detail}",
        )
    review = findings.validate(record, error, files)
    decided = findings.decide(review, rejects=verdict == findings.REJECT)
    if decided == findings.APPROVE and gate_markers(text)[-1:] == [BLOCKED_MARKER]:
        # The reviewer asserted a blocker but the record names nothing to fix.
        # Prose alone must not approve, and there is no finding to hand to a
        # repairer, so send the exact head back for another independent review.
        return Outcome(
            findings.FAILED,
            review=review,
            status="blocked-marker-empty-findings",
            note="The reviewer printed FACTORY_GATE_BLOCKED but its findings record has no "
            "line-anchored blocking finding and no blocker, so there is nothing to repair. "
            "The head returns to review for another independent model; no code change is "
            "assumed.",
        )
    if verdict == findings.REPAIR:
        decided = findings.stricter(findings.REPAIR, decided)
    if decided == findings.FAILED:
        # Blocking content was dropped with no explanation: never post an outcome
        # with a blank status, and never approve. Dropped locations carry raw
        # model text, so sanitize before it reaches a factory comment.
        raw = "; ".join(f"{d.location}: {d.reason}" for d in review.dropped if d.blocking)
        detail = findings.clean_body(ctl.redact_review_text(raw))[:300]
        return Outcome(
            findings.FAILED,
            review=review,
            status="review-findings-dropped-blocking",
            note="Review run failed: blocking content was dropped as unparseable or "
            f"unexplained ({detail}). "
            "The head returns to review.",
        )
    try:
        stale = superseded(ctl, pr=pr, head=head, verdict=decided)
        problem = post(ctl, pr=pr, head=head, reviewer=worker, verdict=decided, review=review)
        for thread in [] if problem else stale:
            ctl.gh_json(["api", "graphql", "-F", f"thread={thread}", "-f", f"query={RESOLVE}"])
    except RuntimeError as exc:
        problem = ctl.redact_review_text(str(exc))[-300:]
    if problem:
        return Outcome(
            findings.FAILED,
            review=review,
            status="review-findings-post-failed",
            note=f"Inline review could not be published: {problem}",
        )
    return Outcome(decided, review=review)
