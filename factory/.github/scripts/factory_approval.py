#!/usr/bin/env python3
"""Exact-head approval recognition for the factory merge guard.

Approval at a head is the union of three proofs:

- a GitHub APPROVED review whose commit is this head;
- a trusted factory marker (``pr-<n>:head-<sha>:...:verdict-approve``) on a
  comment's first line; or
- a semantic approval comment: a trusted commenter naming this head, with a
  ``Model:`` line identifying a reviewer model distinct from the head
  commit's producer model (when the commit trailer names one), whose final
  verdict is approve, and with no later repair verdict at the same head.

Factory lanes post semantic approvals as ordinary comments (all factory
actors share one GitHub account, so a GitHub ``--approve`` review is often
impossible); the semantic path recognizes exactly those comments and fails
closed on anything ambiguous. Only trusted commenters count (workflow bot
or owner/member/collaborator, never an untrusted App) on every path.

Merge authorization uses only the formal path below: a GitHub ``APPROVED``
review by the designated formal reviewer (``FACTORY_FORMAL_REVIEWER``, default
``RotisserieOven``) whose ``commit_id`` is the exact current head. Labels
never count as approval evidence.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Sequence
from datetime import datetime

from factory_strict_pagination import strict_paged_records

_TRUSTED_ASSOC = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
_MODEL_LINE = re.compile(r"(?mi)^[ \t]*Model:[ \t]*(.+?)[ \t]*$")
_VIA_MODEL = re.compile(r"(?mi)^[ \t]*via:[ \t]*local/(\S+)")
_VERDICT = re.compile(
    r"(?mi)^[ \t]*Verdict:[ \t]*(approve|repair|changes[- ]requested)[ \t]*\.?[ \t]*$"
)
_READ_ERRORS = (RuntimeError, ValueError)
_HEX_TOKEN = re.compile(r"\b[0-9a-f]{7,40}\b")


def _gh(args: Sequence[str]) -> str:
    proc = subprocess.run(["gh", *args], text=True, capture_output=True, check=False)
    if proc.returncode:
        raise RuntimeError(proc.stderr.strip() or f"gh {' '.join(args[:2])} failed")
    return proc.stdout


def _approved_at_head(repo: str, pr: int, head: str, gh=_gh) -> bool:
    args = ["api", "--paginate", f"repos/{repo}/pulls/{pr}/reviews?per_page=100", "--jq"]
    out = gh([*args, f'.[] | select(.state == "APPROVED" and .commit_id == "{head}") | .commit_id'])
    return head in out.split()


def _comments(repo: str, pr: int, gh) -> list[dict[str, object]]:
    args = ["api", "--paginate", f"repos/{repo}/issues/{pr}/comments?per_page=100", "--jq"]
    jq = ".[] | {login: .user.login, assoc: .author_association, "
    jq += 'app: (.performed_via_github_app.slug // ""), body: .body}'
    rows: list[dict[str, object]] = []
    for line in gh([*args, jq]).splitlines():
        if line.strip():
            rows.append(json.loads(line))
    return rows


def _trusted(comment: dict[str, object]) -> bool:
    if comment.get("app") not in {"", "github-actions"}:
        return False
    return comment.get("login") == "github-actions[bot]" or comment.get("assoc") in _TRUSTED_ASSOC


def _marker_approved_at_head(repo: str, pr: int, head: str, gh=_gh) -> bool:
    """A trusted exact-head semantic approve marker among the PR comments."""
    for comment in _comments(repo, pr, gh):
        if not _trusted(comment):
            continue
        body = str(comment.get("body") or "")
        first = body.strip().splitlines()[0] if body.strip() else ""
        if f"pr-{pr}:head-{head}:" in first and "verdict-approve" in first:
            return True
    return False


def _model_key(value: str) -> str:
    """The comparable core of a model label: before any note, after any route."""
    return value.split("(", 1)[0].strip().lower().rsplit("/", 1)[-1].strip()


def _producer_models(repo: str, head: str, gh) -> set[str] | None:
    """Model keys from the head commit's trailers; None when the read failed.

    A successfully read commit with no trailer yields an empty set (nothing
    to be distinct from); a failed read is None, which callers treat as
    fail-closed rather than as 'no producer known'.
    """
    try:
        out = gh(["api", f"repos/{repo}/commits/{head}", "--jq", "{message: .commit.message}"])
        message = str(json.loads(out).get("message") or "")
    except _READ_ERRORS:
        return None
    keys = {_model_key(match) for match in _MODEL_LINE.findall(message)}
    keys |= {_model_key(match) for match in _VIA_MODEL.findall(message)}
    return {key for key in keys if key}


def _names_head(body: str, head: str) -> bool:
    """True when the body names this head, per the factory's canonical rule.

    ``factory_outside_verdict.names_head`` accepts any 7+ char hex token in
    the body that prefixes the head (lane comments name the head in titles
    and again in verification commands like ``git show <short>:path``).
    The guard additionally requires the word 'head' somewhere in the body,
    so a bare hash with no head context never qualifies.
    """
    lowered = body.lower()
    if "head" not in lowered:
        return False
    target = head.lower()
    return any(target.startswith(token) for token in _HEX_TOKEN.findall(lowered))


def _final_verdict(body: str) -> str | None:
    found = _VERDICT.findall(body)
    return found[-1].lower().replace(" ", "-") if found else None


def _semantic_approved_at_head(repo: str, pr: int, head: str, gh=_gh) -> bool:
    """A trusted semantic approval comment at this head, not later repaired."""
    try:
        comments = _comments(repo, pr, gh)
    except _READ_ERRORS:
        return False
    producers = _producer_models(repo, head, gh)
    if producers is None:
        return False
    approved = False
    for comment in comments:
        if not _trusted(comment):
            continue
        body = str(comment.get("body") or "")
        if not _names_head(body, head):
            continue
        verdict = _final_verdict(body)
        if verdict in {"repair", "changes-requested"}:
            approved = False
            continue
        if verdict != "approve":
            continue
        models = _MODEL_LINE.findall(body)
        if not models or _model_key(models[-1]) in producers:
            continue
        approved = True
    return approved


FORMAL_REVIEWER_DEFAULT = "RotisserieOven"


def formal_reviewer() -> str:
    """The only login whose formal APPROVED review authorizes a merge."""
    return os.environ.get("FACTORY_FORMAL_REVIEWER") or FORMAL_REVIEWER_DEFAULT


def formal_approval(
    reviews: object,
    *,
    head: str,
    reviewer: str | None = None,
    author_login: str | None = None,
) -> dict[str, object] | None:
    """The formal reviewer's APPROVED review on ``head``, or None.

    Pure: ``reviews`` is the REST reviews list. The newest review by the
    formal reviewer on this exact commit must be APPROVED (a later
    CHANGES_REQUESTED on the same head supersedes an earlier approval), and
    the reviewer must not be the PR author (head-author != reviewer).
    A missing or unreadable author never proves independence.
    """
    author = (author_login or "").strip().lower()
    expected = (reviewer or formal_reviewer()).lower()
    if not author or author == expected or author == "null":
        return None
    best: tuple[str, dict[str, object]] | None = None
    for row in reviews if isinstance(reviews, list) else []:
        if not isinstance(row, dict):
            continue
        login = str((row.get("user") or {}).get("login") or "").lower()
        if login != expected or str(row.get("commit_id") or "") != head:
            continue
        stamp = str(row.get("submitted_at") or "")
        if best is None or stamp >= best[0]:
            best = (stamp, row)
    if best is None:
        return None
    review = best[1]
    if str(review.get("state") or "").upper() != "APPROVED":
        return None
    return review


def formal_approved_at_head(
    repo: str, pr: int, head: str, *, reviewer: str | None = None, gh=_gh
) -> bool:
    """True when the formal reviewer APPROVED this exact head on GitHub."""
    try:
        out = gh(
            [
                "api",
                "--paginate",
                f"repos/{repo}/pulls/{pr}/reviews?per_page=100",
                "--jq",
                ".[] | {login: .user.login, state, commit_id, submitted_at}",
            ]
        )
        reviews = [
            {
                "user": {"login": row.get("login")},
                "state": row.get("state"),
                "commit_id": row.get("commit_id"),
                "submitted_at": row.get("submitted_at"),
            }
            for line in out.splitlines()
            if line.strip()
            for row in [json.loads(line)]
            if isinstance(row, dict)
        ]
        author = gh(
            ["api", f"repos/{repo}/pulls/{pr}", "--jq", ".user.login"]
        ).strip()
    except _READ_ERRORS:
        return False
    return (
        formal_approval(
            reviews, head=head, reviewer=reviewer, author_login=author or None
        )
        is not None
    )


def _valid_review_timestamp(stamp: object) -> bool:
    """GitHub's canonical second-resolution UTC timestamp, with a valid calendar date."""
    if not isinstance(stamp, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", stamp
    ):
        return False
    try:
        datetime.fromisoformat(stamp)
    except ValueError:
        return False
    return True


def formal_head_approval(repo: str, pr: int, head: str, fetch) -> bool:
    """Formal approval via a REST ``fetch(path)`` reader; fails closed."""
    try:
        rows = strict_paged_records(fetch, f"pulls/{pr}/reviews")
        seen: set[int] = set()
        for row in rows:
            review_id = row.get("id")
            user = row.get("user")
            login = user.get("login") if isinstance(user, dict) else None
            state = row.get("state")
            commit = row.get("commit_id")
            stamp = row.get("submitted_at")
            if (
                type(review_id) is not int or review_id <= 0 or review_id in seen
                or not isinstance(login, str) or not login.strip()
                or not isinstance(state, str)
                or state not in {
                    "APPROVED", "CHANGES_REQUESTED", "COMMENTED", "DISMISSED", "PENDING"
                }
                or not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit)
                or (
                    not (state == "PENDING" and stamp is None)
                    and not _valid_review_timestamp(stamp)
                )
            ):
                return False
            seen.add(review_id)
        pull = fetch(f"pulls/{pr}")
        author = str(((pull or {}).get("user") or {}).get("login") or "")
    except Exception:  # noqa: BLE001 - unreadable reviews never approve
        return False
    return formal_approval(rows, head=head, author_login=author or None) is not None


def strip_stale_approved(repo: str, rows: list[dict], gh=_gh) -> dict[str, object]:
    """Remove ``factory:approved`` where no formal approval backs it.

    ``rows`` are open-PR dicts (number/head_sha/labels/head_ref). The label
    is legacy visibility only; when the formal reviewer's APPROVED review is
    not on the exact current head it is stripped so the false signal dies.
    """
    stripped: list[dict[str, object]] = []
    kept: list[dict[str, object]] = []
    errors: list[dict[str, object]] = []
    for row in rows:
        labels = [str(x) for x in row.get("labels") or []]
        if "factory:approved" not in labels:
            continue
        is_factory = (
            "factory" in labels
            or any(name.startswith("factory:") for name in labels)
            or str(row.get("head_ref") or "").startswith("factory/")
        )
        if not is_factory:
            continue
        number, head = int(str(row.get("number"))), str(row.get("head_sha") or "")
        if not head:
            errors.append({"pr": number, "error": "pull request has no head SHA"})
            continue
        if formal_approved_at_head(repo, number, head, gh=gh):
            kept.append({"pr": number, "head": head})
            continue
        try:
            gh(["api", "--method", "DELETE",
                f"repos/{repo}/issues/{number}/labels/factory:approved", "--silent"])
            stripped.append({"pr": number, "head": head})
        except RuntimeError as exc:
            errors.append({"pr": number, "error": str(exc)})
    return {"stripped": stripped, "kept": kept, "errors": errors}


def exact_head_approved(repo: str, pr: int, head: str, gh=_gh) -> bool:
    """GitHub approval at this head, the trusted marker, or a semantic approval."""
    return (
        _approved_at_head(repo, pr, head, gh=gh)
        or _marker_approved_at_head(repo, pr, head, gh=gh)
        or _semantic_approved_at_head(repo, pr, head, gh=gh)
    )
