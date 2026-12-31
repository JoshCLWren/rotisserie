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

import os
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, TypeVar

sys.path.insert(0, str(Path(__file__).resolve().parent))
import factory_review_findings as findings  # noqa: E402
from factory_strict_pagination import IncompleteHistory, strict_paged_records  # noqa: E402

# Review thread decisions consume inspected evidence only; the controller owns reads.
_GateResult = TypeVar("_GateResult")
_GateFactory = Callable[[Literal["pass", "retry", "deny"], str], _GateResult]

def interpret_review_threads(  # noqa: UP047 - deployed system Python may predate 3.12.
    nodes: object | None,
    *,
    head: str,
    has_next_page: bool = False,
    gate_result: _GateFactory[_GateResult],
    advisory_review_thread: Callable[[list[dict[str, Any]]], bool],
) -> _GateResult:
    """Pure exact-head unresolved-thread interpretation."""
    if has_next_page:
        return gate_result("retry", "review thread pagination was incomplete")
    if not isinstance(nodes, list):
        return gate_result("retry", "review thread payload was unavailable")
    for node in nodes:
        if not isinstance(node, dict):
            return gate_result("retry", "review thread payload contained an invalid row")
        if bool(node.get("isResolved")):
            continue
        comments = node.get("comments")
        if not isinstance(comments, dict):
            return gate_result("retry", "unresolved review thread lacked comment metadata")
        if bool((comments.get("pageInfo") or {}).get("hasNextPage")):
            return gate_result("retry", "review thread comments were only partially inspected")
        comment_nodes = comments.get("nodes")
        if not isinstance(comment_nodes, list) or not comment_nodes:
            return gate_result("retry", "unresolved review thread lacked commit metadata")
        # Retired-reviewer and factory non-blocking finding threads never hold a head.
        if all(isinstance(c, dict) for c in comment_nodes) and advisory_review_thread(
            comment_nodes
        ):
            continue
        saw_commit = False
        for comment in comment_nodes:
            if not isinstance(comment, dict):
                return gate_result("retry", "review thread comment metadata was invalid")
            commit = comment.get("commit")
            if not isinstance(commit, dict) or not commit.get("oid"):
                return gate_result("retry", "review thread comment lacked a commit SHA")
            saw_commit = True
            if str(commit["oid"]) == head:
                return gate_result("deny", "current head has an unresolved review thread")
        if not saw_commit:
            return gate_result("retry", "unresolved review thread could not be head-scoped")
    return gate_result("pass", "no current-head review thread blockers")


def review_thread_query_required(  # noqa: UP047 - same deployed Python boundary.
    comments: object | None,
    *,
    head: str,
    gate_result: _GateFactory[_GateResult],
    flatten_pages: Callable[[object | None], list[dict[str, Any]]],
) -> _GateResult | None:
    """Use REST review comments to decide whether GraphQL thread state is needed.

    A review thread cannot exist without at least one inline review comment. If REST
    proves every inline comment belongs to an older head, unresolved thread state
    cannot block the exact current head and the GraphQL query is unnecessary. A
    missing commit id fails closed by requiring the GraphQL query.
    """
    rows = flatten_pages(comments)
    for comment in rows:
        author = (comment.get("user") or {}).get("login")
        if author in {"coderabbitai", "coderabbitai[bot]"}:
            continue
        commit_id = comment.get("commit_id")
        if not commit_id or str(commit_id) == head:
            return None
    return gate_result("pass", "no current-head review thread blockers")


# Review display evidence formatting is pure; the controller supplies its marker.
SENSITIVE_ASSIGNMENT_RE = re.compile(
    r"(?i)([\"']?[A-Z][A-Z0-9_]*(?:TOKEN|SECRET|PASSWORD|API_KEY|DATABASE_URL|REDIS_URL|POSTGRES_URL)[\"']?\s*[=:]\s*[\"']?)([^\"'\s,}]+)"
)
BEARER_RE = re.compile(r"(?i)(authorization\s*:\s*bearer\s+)\S+")
GITHUB_TOKEN_RE = re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{20,}\b")
API_KEY_RE = re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b")

def redact_review_text(text: str) -> str:
    """Redact common credential shapes before review output reaches GitHub."""
    text = SENSITIVE_ASSIGNMENT_RE.sub(r"\1[REDACTED]", text)
    text = BEARER_RE.sub(r"\1[REDACTED]", text)
    text = GITHUB_TOKEN_RE.sub("[REDACTED_GITHUB_TOKEN]", text)
    return API_KEY_RE.sub("[REDACTED_API_KEY]", text)


def semantic_review_excerpt(text: str, *, marker_text: str) -> str:
    """Keep semantic findings ahead of appended inspection proof or raw diff.

    The inspection command is evidence for APPROVE, but its diff body is never
    itself a REPAIR diagnosis. Preserve the last 7000 chars of semantic output
    rather than letting thousands of changed lines evict the model's findings.
    """
    semantic, marker, evidence = text.partition(marker_text)
    # Older worker logs sometimes contain a diff without a delimiting marker.
    semantic = re.split(r"(?m)^diff --git ", semantic, maxsplit=1)[0]
    excerpt = redact_review_text(semantic[-7000:])
    if marker:
        command = re.search(
            r"(?m)^(?:gh pr diff [0-9]+|gh api repos/[^/\s]+/[^/\s]+/pulls/[0-9]+/files)\s*$",
            evidence,
        )
        if command:
            excerpt += f"\n{marker_text}\n{command.group(0).strip()}"
    return excerpt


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
    "pullRequest(number:$number){reviewThreads(first:100){pageInfo{hasNextPage} nodes{id "
    "isResolved comments(first:1){nodes{body author{login __typename}}}}}}}}"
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
        if not paired[index]
        and GATE_RE.fullmatch(
            stripped := re.sub(r"^#{1,6}[ \t]+", "", line.strip("*_`").strip()).strip("*_`").strip()
        )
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


def _changed_file_count(ctl: Any, resource: str, head: str) -> int:
    pull = ctl.gh_json(["api", resource])
    current = pull.get("head") if isinstance(pull, dict) else None
    if not isinstance(current, dict) or not head or current.get("sha") != head:
        raise RuntimeError("changed-file count does not belong to the reviewed head")
    count = pull.get("changed_files")
    if type(count) is not int or not 0 <= count <= 3000:  # REST PR files endpoint limit
        raise RuntimeError("missing or unsupported changed_files count")
    return count


def head_files(ctl: Any, pr: int, head: str) -> list[dict[str, Any]]:
    """Only validate review anchors against a complete inventory for the reviewed head."""
    resource = f"repos/{ctl.REPO}/pulls/{pr}"
    count = _changed_file_count(ctl, resource, head)
    try:
        files = strict_paged_records(lambda path: ctl.gh_json(["api", path]), f"{resource}/files")
    except IncompleteHistory as exc:
        raise RuntimeError(str(exc)) from exc
    if _changed_file_count(ctl, resource, head) != count:
        raise RuntimeError("changed-file inventory moved during pagination")
    if len(files) != count:
        raise RuntimeError(f"PR declares {count} changed files but returned {len(files)}")
    paths: set[str] = set()
    for row in files:
        path = row.get("filename")
        if not isinstance(path, str) or not path or path in paths:
            raise RuntimeError("missing or duplicate changed-file path")
        paths.add(path)
    return files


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
    # Formal review posts as the reviewer identity when configured; the
    # reviewer token is injected for this command only, never logged.
    from factory_adopter import credential_env

    created = ctl.json_object(
        ctl.gh_json(
            ["api", "--method", "POST", f"repos/{ctl.REPO}/pulls/{pr}/reviews", "--input", "-"],
            input_json=payload,
            env=credential_env("review", dict(os.environ)),
        )
    )
    review_id = created.get("id") if created else None
    if not review_id:
        return "GitHub did not return the posted review"
    if not payload["comments"]:
        return ""
    rows = ctl.flatten_pages(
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
    data = (
        ctl.json_object(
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
        or {}
    )
    threads = (((data.get("data") or {}).get("repository") or {}).get("pullRequest") or {}).get(
        "reviewThreads"
    ) or {}
    if (threads.get("pageInfo") or {}).get("hasNextPage"):
        raise RuntimeError("review threads were only partially read")
    return findings.superseded_threads(
        threads.get("nodes") or [], pr=pr, head=head, verdict=verdict
    )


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
        files = head_files(ctl, pr, head)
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
