"""Submit the formal approval once the factory's own gates have passed.

Called only from the trusted CI reconciliation step, which runs no model, after
the independent-reviewer and required-check gates have allowed the head.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Iterable
from typing import Any

from factory_approval_policy import formal_reviewer, reviewer_for

REVIEWER_TOKEN_ENV = "FACTORY_REVIEWER_TOKEN"
OWNER_TOKEN_ENV = "FACTORY_OWNER_REVIEWER_TOKEN"


def ensure(ctl: Any, pr: int, head: str, approvers: Iterable[str]) -> bool:
    """True when the PR holds a formal approval, submitting one if it is missing.

    False parks the PR at factory:ci; it is never ready without the approval.
    """
    if ctl.formal_head_approval(pr, head):
        return True
    return submit(ctl, pr, head, approvers) and ctl.formal_head_approval(pr, head)


def submit(ctl: Any, pr: int, head: str, approvers: Iterable[str]) -> bool:
    """Post an APPROVED review on ``head`` from an account that did not open the PR."""
    live = ctl.pr_json(pr)
    author = str((live.get("author") or {}).get("login") or "")
    if not author or live.get("headRefOid") != head:
        return False
    login = reviewer_for(author, repo=ctl.REPO)
    if login is None:
        return False
    standing = ctl.factory_approval.formal_pr_approval(ctl.REPO, pr, ctl.repo_fetch)
    if standing and not standing["approved"] and standing["reviewed_sha"] == head:
        return False
    owner_approves = login.lower() != formal_reviewer().lower()
    token = os.environ.get(OWNER_TOKEN_ENV if owner_approves else REVIEWER_TOKEN_ENV, "")
    if not token:
        return False
    names = ", ".join(sorted(approvers))
    payload = {
        "commit_id": head,
        "event": "APPROVE",
        "body": f"Independent factory review ({names}) approved {head} "
        "and the required checks pass.\n\nVerdict: approve",
    }
    env = {**os.environ, "GH_TOKEN": token}
    try:
        if owner_approves:
            identity = ctl.json_object(ctl.gh_json(["api", "user"], env=env))
            if str(identity.get("login") or "").lower() != login:
                return False
        posted = ctl.gh_json(
            ["api", "--method", "POST", f"repos/{ctl.REPO}/pulls/{pr}/reviews", "--input", "-"],
            input_json=payload,
            env=env,
        )
    except RuntimeError as exc:
        print(f"PR #{pr}: formal approval not posted: {exc}", file=sys.stderr)
        return False
    return bool(ctl.json_object(posted).get("id"))
