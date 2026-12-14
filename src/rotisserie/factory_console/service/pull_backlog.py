"""Why factory pull requests are still open: blocker, age and rejected approvals.

One GraphQL read of every open pull request brings its labels, mergeability and
check state together. Blockers come from the factory's own state labels, so the
console never invents a stage. For a PR the acceptance gate rejected, the newest
rejection at its current head is read from the comment marker and quoted, because
that reason (not the code) is usually what keeps the PR in review. Opened and
merged counts for a window show whether the backlog is growing.

Read-only. Callers render the result; nothing here writes.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from urllib.parse import quote

from rotisserie.factory_console import runtime
from rotisserie.factory_console.github import (
    GitHub,
    GitHubError,
    Obj,
    integer,
    items,
    obj,
    string,
    timestamp,
)
from rotisserie.factory_console.service import providers

OPEN_PULLS = """
query($owner: String!, $name: String!) {
  repository(owner: $owner, name: $name) {
    pullRequests(first: 100, states: OPEN, orderBy: {field: CREATED_AT, direction: ASC}) {
      totalCount
      pageInfo { hasNextPage }
      nodes {
        number title url isDraft createdAt mergeable headRefOid reviewDecision
        labels(first: 50) { nodes { name } }
        commits(last: 1) { nodes { commit { statusCheckRollup { state } } } }
      }
    }
  }
}
"""
APPROVAL = re.compile(r"(?m)^Approval rejected:\s*(?P<text>.+?)\s*$")
LIMIT_NAMES = (
    ("FACTORY_PR_WIP_LIMIT", "open pull request"),
    ("FACTORY_REVIEW_BACKLOG_LIMIT", "review backlog"),
    ("FACTORY_ENTRY_CAP", "new work entry"),
)
BLOCKER_ORDER = (
    "merge-conflict",
    "gate-rejected",
    "changes-requested",
    "parked",
    "checks-failing",
    "ready",
    "review",
    "unowned",
)
# Completion stages consume fleet time before a merge, so they count toward
# FACTORY_REVIEW_BACKLOG_LIMIT. A parked/unowned PR holds no lease.
COMPLETION_BLOCKERS = frozenset(
    {
        "merge-conflict",
        "gate-rejected",
        "changes-requested",
        "checks-failing",
        "review",
    }
)
_OWNER = re.compile(r"factory:\d+")


def leased_pr(labels: Iterable[str]) -> bool:
    """Whether this PR holds a worker lease, the count FACTORY_PR_WIP_LIMIT limits."""
    names = set(labels)
    if names & {"factory:unowned", "factory:ready", "factory:parked", "factory:blocked"}:
        return False
    return any(_OWNER.fullmatch(name) for name in names)


BLOCKER_TEXT = {
    "merge-conflict": "resolve the conflict with main",
    "gate-rejected": "the acceptance gate rejected the review evidence",
    "changes-requested": "repair the review findings",
    "parked": "the loop breaker parked it; it needs a new head or an owner",
    "checks-failing": "required checks are red; run a CI repair",
    "ready": "every merge gate passes; it waits for the merge",
    "review": "waiting for an exact-head review",
    "unowned": "no next-action owner label",
}


@dataclass(frozen=True)
class Pull:
    number: int
    title: str
    url: str
    blocker: str
    blocker_text: str
    age_hours: float
    mergeable: str
    checks: str
    labels: tuple[str, ...]
    head: str = ""  # current head SHA; "" when GitHub did not return one
    draft: bool = False
    gate_reason: str = ""
    gate_rejections: int = 0

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True)
class Backlog:
    pulls: tuple[Pull, ...]
    window_hours: int
    created: int
    merged: int
    closed: int
    limits: dict[str, dict[str, int]]
    notes: tuple[str, ...]
    leased: int = 0
    completion_backlog: int = 0
    truncated: bool = False

    @property
    def by_blocker(self) -> dict[str, int]:
        return dict(Counter(pull.blocker for pull in self.pulls))

    def to_dict(self) -> dict[str, object]:
        return {
            "open": len(self.pulls),
            "by_blocker": self.by_blocker,
            "window_hours": self.window_hours,
            "created": self.created,
            "merged": self.merged,
            "closed_unmerged": self.closed,
            "net_open": self.created - self.merged - self.closed,
            "limits": self.limits,
            "notes": list(self.notes),
            "leased": self.leased,
            "completion_backlog": self.completion_backlog,
            "truncated": self.truncated,
            "pulls": [pull.to_dict() for pull in self.pulls],
        }


def blocker_of(labels: Iterable[str], mergeable: str, checks: str) -> str:
    """The one thing that holds this PR next, in the order that stops a merge first."""
    names = set(labels)
    if mergeable == "CONFLICTING" or "factory:merge-conflict" in names:
        return "merge-conflict"
    if "factory:gate-rejected" in names:
        return "gate-rejected"
    if "factory:changes-requested" in names:
        return "changes-requested"
    if "factory:parked" in names:
        return "parked"
    if checks in ("FAILURE", "ERROR"):
        return "checks-failing"
    if "factory:ready" in names:
        return "ready"
    if "factory:review" in names:
        return "review"
    return "unowned"


def _labels(row: Obj) -> tuple[str, ...]:
    found = obj(row.get("labels"))
    return tuple(
        sorted(
            name for name in (string(node, "name") for node in items(found.get("nodes"))) if name
        )
    )


def _checks(row: Obj) -> str:
    nodes = items(obj(row.get("commits")).get("nodes"))
    commit = obj(nodes[0].get("commit")) if nodes else {}
    return string(obj(commit.get("statusCheckRollup")), "state")


def _head(row: Obj) -> str:
    return string(row, "headRefOid").lower()


def gate_reason(github: GitHub, number: int, head: str) -> tuple[str, int]:
    """The newest acceptance-gate rejection at this head, and how many there were."""
    try:
        comments = items(github.repo_api(f"issues/{number}/comments?per_page=100"))
    except GitHubError:
        return "", 0
    bodies = [string(row, "body") for row in comments]
    escalation = runtime.module("factory_acceptance_escalation")
    count = int(escalation.prior(bodies, pr=number, head=head))
    reason = ""
    for body in bodies:
        found = escalation.MARKER_RE.search(body)
        if not found or int(found["pr"]) != number or found["head"] != head:
            continue
        match = APPROVAL.search(body)
        if match:
            reason = match["text"]
    return reason, count


def open_pulls(github: GitHub) -> tuple[list[Obj], bool]:
    """Every open pull request, and whether GitHub has more than the first page."""
    owner, name = github.repo.split("/", 1)
    raw = json.loads(
        github.gh(
            "api",
            "graphql",
            "-f",
            f"query={OPEN_PULLS}",
            "-f",
            f"owner={owner}",
            "-f",
            f"name={name}",
        )
    )
    repository = obj(obj(obj(raw).get("data")).get("repository"))
    connection = obj(repository.get("pullRequests"))
    truncated = obj(connection.get("pageInfo")).get("hasNextPage") is True
    return items(connection.get("nodes")), truncated


def count(github: GitHub, query: str) -> int:
    """How many results a search has, without listing them."""
    raw = obj(github.api(f"search/issues?q={quote(query)}&per_page=1"))
    total = raw.get("total_count")
    return total if isinstance(total, int) else 0


def limits(github: GitHub) -> dict[str, dict[str, int]]:
    """The adopter's configured backpressure limits next to the factory defaults."""
    variables = providers.repository_variables(github)
    known = {setting.name: setting for setting in runtime.settings()}
    found: dict[str, dict[str, int]] = {}
    for name, _ in LIMIT_NAMES:
        setting = known.get(name)
        default = int(setting.default) if setting and setting.default.isdecimal() else 0
        found[name] = {"value": runtime.setting_integer(name, variables), "default": default}
    return found


def notes_for(
    limits_now: Mapping[str, Mapping[str, int]],
    opens: int,
    created: int,
    merged: int,
    closed: int,
) -> tuple[str, ...]:
    """Plain statements about why the backlog grows, strongest first.

    Limit values are not advice: the caller renders the live count against each
    configured limit, so a deliberately disabled backpressure limit stays
    neutral instead of producing a permanent warning.
    """
    found: list[str] = []
    if created > merged + closed:
        found.append(
            f"{created} opened, {merged} merged and {closed} closed without merging in the "
            f"window: more pull requests entered than left"
        )
    return tuple(found)


def classify_rows(
    rows: Iterable[Obj], *, now: datetime, github: GitHub | None = None
) -> tuple[Pull, ...]:
    """Classify open-PR nodes by blocker, oldest first within each blocker.

    Pass ``github`` to also read the acceptance-gate rejection at each rejected
    PR's current head; without it ``gate_reason`` stays empty, so a caller that
    only needs the grouping (``baste refill``) adds no per-PR comment reads.
    """
    found: list[Pull] = []
    for row in rows:
        number = integer(row, "number") or 0
        labels = _labels(row)
        mergeable = string(row, "mergeable")
        checks = _checks(row)
        blocker = blocker_of(labels, mergeable, checks)
        reason, rejections = (
            gate_reason(github, number, _head(row))
            if github is not None and blocker == "gate-rejected"
            else ("", 0)
        )
        at = timestamp(row, "createdAt")
        age = round((now - at).total_seconds() / 3600, 1) if at else 0.0
        found.append(
            Pull(
                number=number,
                title=string(row, "title"),
                url=string(row, "url"),
                blocker=blocker,
                blocker_text=BLOCKER_TEXT[blocker],
                age_hours=age,
                mergeable=mergeable,
                checks=checks,
                labels=labels,
                head=_head(row),
                draft=row.get("isDraft") is True,
                gate_reason=reason,
                gate_rejections=rejections,
            )
        )
    found.sort(key=lambda pull: (BLOCKER_ORDER.index(pull.blocker), -pull.age_hours))
    return tuple(found)


def read(github: GitHub, *, now: datetime, since: datetime) -> Backlog:
    """Read the whole open-PR backlog and the window's opened and merged counts."""
    rows, truncated = open_pulls(github)
    hours = max(1, round((now - since).total_seconds() / 3600))
    iso = since.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    created = count(github, f"repo:{github.repo} is:pr created:>={iso}")
    merged = count(github, f"repo:{github.repo} is:pr is:merged merged:>={iso}")
    closed = count(github, f"repo:{github.repo} is:pr is:closed is:unmerged closed:>={iso}")
    limits_now = limits(github)
    found = list(classify_rows(rows, now=now, github=github))
    return Backlog(
        pulls=tuple(found),
        window_hours=hours,
        created=created,
        merged=merged,
        closed=closed,
        limits=limits_now,
        notes=notes_for(limits_now, len(found), created, merged, closed),
        leased=sum(1 for pull in found if leased_pr(pull.labels)),
        completion_backlog=sum(1 for pull in found if pull.blocker in COMPLETION_BLOCKERS),
        truncated=truncated,
    )
