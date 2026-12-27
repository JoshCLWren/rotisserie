"""Submit the formal approval once the factory's own gates have passed.

Called only from the trusted CI reconciliation step, which runs no model, after
the independent-reviewer and required-check gates have allowed the head.
"""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from typing import Any

from factory_approval_policy import formal_reviewer, reviewer_for

REVIEWER_TOKEN_ENV = "FACTORY_REVIEWER_TOKEN"
OWNER_TOKEN_ENV = "FACTORY_OWNER_REVIEWER_TOKEN"

# A model receipt is a single exact token, not a worker ID, tool description,
# or an invented substitute for missing execution identity.
_MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/+-]*")
_UNKNOWN_MODELS = frozenset({
    "unknown", "unavailable", "none", "n/a", "outside-approval", "model-unavailable",
    "unknown-model", "model-unknown", "model-id-unavailable", "not-available",
})


@dataclass(frozen=True)
class BoardApprovers:
    """Already-authorized outside review evidence, carried through CI promotion.

    The iterable retains the original display/approver contract. Its separate
    source model field is never inferred from an ordinary approver iterable.
    """

    model: str = ""
    source_url: str = ""

    def __iter__(self) -> Iterator[str]:
        yield self.model or "outside-approval"

    def receipt_lines(self, repo: str, pr: int) -> list[str]:
        lines = []
        # Only link to the matching target's GitHub source review/comment.
        target = re.escape(f"https://github.com/{repo}/pull/{pr}#")
        if re.fullmatch(target + r"(?:pullrequestreview|issuecomment)-[1-9][0-9]*", self.source_url):
            lines.append(f"Source review: {self.source_url}")
        if (
            self.model.lower() not in _UNKNOWN_MODELS
            and _MODEL_ID.fullmatch(self.model)
            and any(c.isdigit() or c in "/-" for c in self.model)
        ):
            lines.append(f"Model: {self.model}")
        return lines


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
    source = approvers.receipt_lines(ctl.REPO, pr) if isinstance(approvers, BoardApprovers) else []
    payload = {
        "commit_id": head,
        "event": "APPROVE",
        "body": f"Independent factory review ({names}) approved {head} "
        "and the required checks pass.\n\n" + "\n".join([*source, "Verdict: approve"]),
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
