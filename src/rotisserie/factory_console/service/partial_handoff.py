"""Explicit, claim-bound nonclosing implementation delivery evidence."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from rotisserie.factory_console import runtime
from rotisserie.factory_console.github import GitHub, obj, string
from rotisserie.factory_console.service import handoff_receipt

PART = re.compile(
    r"(?i)\bpart\s+of\s+(?:https://github\.com/[\w.-]+/[\w.-]+/issues/|"
    r"(?:[\w.-]+/[\w.-]+)?#)\d+"
)
LOCAL = re.compile(r"(?i)^Part of #([1-9]\d*)[.]?$")
TOKEN = re.compile(r"(?m)^Claim:[ \t]*(.*)$")
# Every form GitHub accepts after a closing keyword: #N, owner/repo#N, issue URL.
CLOSING = re.compile(
    r"(?i)\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?):?\s+"
    r"(?:https://github\.com/(?P<url_repo>[\w.-]+/[\w.-]+)/issues/(?P<url_n>\d+)"
    r"|(?P<repo>[\w.-]+/[\w.-]+)?#(?P<n>\d+))"
)


def has_partial(body: str) -> bool:
    return bool(PART.search(body))


def local_target(body: str) -> int | None:
    """Only one standalone local declaration, not prose/foreign/multiple links."""
    matches = [LOCAL.fullmatch(line.strip()) for line in body.splitlines()]
    found = [int(match[1]) for match in matches if match]
    return found[0] if len(found) == 1 and len(PART.findall(body)) == 1 else None


def _moment(value: object) -> datetime:
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        raise ValueError("partial handoff timestamp is missing or invalid") from None
    if parsed.tzinfo is None:
        raise ValueError("partial handoff timestamp lacks an offset")
    return parsed


def validate(github: GitHub, claim: Mapping[str, Any], pr: dict[str, Any]) -> None:
    """Reject any partial evidence not demonstrably fenced by this accepted claim."""
    number = int(str(claim["target"]).split(":")[1])
    body, title = string(pr, "body"), string(pr, "title")
    head = obj(pr.get("head"))
    branch = string(head, "ref")
    token = str(claim.get("claim_id") or "")
    refs, embedded = handoff_receipt.links(body)
    if (
        local_target(body) != number
        or len(refs) != 1
        or embedded
        or CLOSING.search(body)
        or CLOSING.search(title)
        or PART.search(title)
        or not handoff_receipt.CLAIM_ID.fullmatch(token)
        or TOKEN.findall(body) != [token]
    ):
        raise ValueError(
            "partial handoff requires one standalone Part of #N and matching Claim UUID"
        )
    if (
        pr.get("state") != "open"
        or pr.get("draft") is not False
        or not branch
        or not re.fullmatch(r"[a-f0-9]{40}", string(head, "sha"))
        or string(obj(head.get("repo")), "full_name").casefold() != github.repo.casefold()
        or string(obj(obj(pr.get("base")).get("repo")), "full_name").casefold()
        != github.repo.casefold()
        or not claim.get("actor")
        or string(obj(pr.get("user")), "login").casefold() != str(claim["actor"]).casefold()
        or _moment(pr.get("created_at")) <= _moment(claim.get("offer_at"))
    ):
        raise ValueError("partial handoff PR is not an exact new same-repository claimant PR")
    named = re.match(r"^(?:issue[-/]|factory/work-checkpoints/issue-)([1-9]\d*)(?:[-/]|$)", branch)
    if named and int(named[1]) != number:
        raise ValueError("partial handoff branch identifies another issue")
    acceptance = runtime.module("factory_issue_acceptance")
    if acceptance.linked_issue_mode(branch, body) != (number, True):
        raise ValueError("partial handoff branch does not match the claimed issue")
    issue = obj(github.repo_api(f"issues/{number}"))
    if issue.get("state") != "open" or "pull_request" in issue:
        raise ValueError("partial handoff issue must remain open")


def metadata_digest(pr: dict[str, Any]) -> str:
    """Bind partial evidence metadata, not merely its mutable title/body or SHA."""
    head, base = obj(pr.get("head")), obj(pr.get("base"))
    snapshot = [
        pr.get("number"),
        pr.get("state"),
        pr.get("draft"),
        pr.get("created_at"),
        string(obj(pr.get("user")), "login"),
        pr.get("title"),
        pr.get("body"),
        head.get("ref"),
        head.get("sha"),
        string(obj(head.get("repo")), "full_name"),
        base.get("ref"),
        string(obj(base.get("repo")), "full_name"),
    ]
    return hashlib.sha256(json.dumps(snapshot, ensure_ascii=False).encode()).hexdigest()


def proves(github: GitHub, claim: Mapping[str, Any], pr: dict[str, Any]) -> bool:
    if not has_partial(string(pr, "body")) or (
        runtime.module("factory_work_policy").issue_explicitly_closed_by_pr(pr) is not None
    ):
        return True
    try:
        validate(github, claim, pr)
    except ValueError:
        return False
    return True
