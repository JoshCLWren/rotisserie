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
"""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Sequence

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


def exact_head_approved(repo: str, pr: int, head: str, gh=_gh) -> bool:
    """GitHub approval at this head, the trusted marker, or a semantic approval."""
    return (
        _approved_at_head(repo, pr, head, gh=gh)
        or _marker_approved_at_head(repo, pr, head, gh=gh)
        or _semantic_approved_at_head(repo, pr, head, gh=gh)
    )
