"""Why factory pull requests are still open: blocker, age and rejected approvals.

One GraphQL read of every open pull request brings its labels, mergeability and
check state together, with the window counts aliased into the same request.
Blockers come from the factory's own state labels, so the console never invents
a stage. For PRs the acceptance gate rejected, the newest rejection at its
current head is read from the comment markers in batched aliased GraphQL reads
(REST per PR when a batch fails) and quoted, because that reason (not the code)
is usually what keeps the PR in review.

Read-only. Callers render the result; nothing here writes.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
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

_PULLS_FIELD = (
    "pullRequests(first: 100, states: OPEN, orderBy: {field: CREATED_AT, direction: ASC}) {\n"
    "  totalCount pageInfo { hasNextPage }\n"
    "  nodes { number title url isDraft createdAt mergeable headRefOid reviewDecision\n"
    "    reviews(last: 50) { pageInfo { hasPreviousPage }\n"
    "      nodes { state commit { oid } author { login } } }\n"
    "    labels(first: 50) { nodes { name } }\n"
    "    commits(last: 1) { nodes { commit { statusCheckRollup { state } } } } } }\n"
)
OPEN_PULLS = (
    "query($owner: String!, $name: String!) {\n"
    "  repository(owner: $owner, name: $name) {\n" + _PULLS_FIELD + "  }\n}\n"
)
# Window counts ride the same request as three aliased ``issueCount`` searches.
OPEN_PULLS_WITH_COUNTS = (
    "query($owner: String!, $name: String!, $created: String!, "
    "$merged: String!, $closed: String!) {\n"
    "  repository(owner: $owner, name: $name) {\n" + _PULLS_FIELD + "  }\n"
    "  created: search(query: $created, type: ISSUE, first: 1) { issueCount }\n"
    "  merged: search(query: $merged, type: ISSUE, first: 1) { issueCount }\n"
    "  closed: search(query: $closed, type: ISSUE, first: 1) { issueCount }\n}\n"
)
# Gate-rejected PRs per batched comment read; bounds one response's comment
# bodies while still replacing one REST read per PR with one GraphQL read.
GATE_COMMENTS_PER_REQUEST = 10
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
    "review": "waiting for a review of the current commit",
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
    # Approval on the current commit proven by the fetched reviews: "yes",
    # "none-at-head", "changes-requested", or "" when the row carried no
    # review commits to prove anything about the head.
    approval_state: str = ""

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


# Buckets where the GitHub review decision decides what happens next: ready
# should already carry an approval on the current commit, review waits for one, and
# changes-requested is the review outcome itself. Other buckets block for
# reasons approval does not change, so their rows stay as they were; every
# pull still carries approval_state in JSON.
APPROVAL_SUFFIX_BLOCKERS = frozenset({"ready", "review", "changes-requested"})


def approval_suffix(pull: Pull) -> str:
    """Compact row suffix naming the approval state for the current commit, or "" to stay silent."""
    if pull.blocker not in APPROVAL_SUFFIX_BLOCKERS or not pull.approval_state:
        return ""
    return f"  approval:{pull.approval_state}"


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


def approval_state(row: Obj, head: str) -> str:
    """Approval on the current commit proven by the review data already fetched for this row.

    ``yes`` requires GitHub's APPROVED decision and the author's latest
    APPROVED review (the latest-per-author rule ``refresh`` uses) sitting on
    the current head. Anything short of proof stays conservative:

    - a truncated reviews window (``hasPreviousPage``) cannot prove an
      approval on the current commit, because an older changes-requested review may sit
      outside the window, so it yields "" (unknown) for every decision except
      CHANGES_REQUESTED, which short-circuits above;
    - an APPROVED decision with no fetched review nodes (or no ``reviews``
      mapping at all) proves nothing about the head, so it stays "".
    """
    decision = string(row, "reviewDecision")
    if decision == "CHANGES_REQUESTED":
        return "changes-requested"
    fetched = row.get("reviews")
    if not isinstance(fetched, Mapping):
        return "" if decision == "APPROVED" else "none-at-head"
    if obj(fetched.get("pageInfo")).get("hasPreviousPage") is True:
        return ""
    if decision != "APPROVED" or not head:
        return "none-at-head"
    nodes = items(obj(fetched).get("nodes"))
    if not nodes:
        return ""
    latest: dict[str, tuple[str, str]] = {}
    for node in nodes:
        state = string(node, "state")
        if state not in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
            continue
        author = string(obj(node.get("author")), "login")
        oid = string(obj(node.get("commit")), "oid").lower()
        # Reviews with no attributable author (deleted/ghost accounts) share
        # the "" key, so a later ghost review supersedes an earlier ghost
        # approval instead of leaving a stale approval standing.
        latest[author] = (state, oid)
    if any(state == "CHANGES_REQUESTED" for state, _ in latest.values()):
        return "changes-requested"
    if any(state == "APPROVED" and oid == head for state, oid in latest.values()):
        return "yes"
    return "none-at-head"


def _gate_reason_from_bodies(bodies: list[str], number: int, head: str) -> tuple[str, int]:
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


def gate_reason(github: GitHub, number: int, head: str) -> tuple[str, int]:
    """The newest acceptance-gate rejection at this head, and how many there were."""
    try:
        comments = items(github.repo_api(f"issues/{number}/comments?per_page=100"))
    except GitHubError:
        return "", 0
    bodies = [string(row, "body") for row in comments]
    return _gate_reason_from_bodies(bodies, number, head)


def _gate_comments_query(numbers: Sequence[int]) -> str:
    aliases = "".join(
        f"    pr{number}: pullRequest(number: {number}) "
        f"{{ comments(first: 100) {{ nodes {{ body }} }} }}\n"
        for number in numbers
    )
    head = "query($owner: String!, $name: String!) {\n  repository(owner: $owner, name: $name) {\n"
    return head + aliases + "  }\n}\n"


def _graphql(github: GitHub, query: str, **variables: str) -> Obj:
    """One GraphQL request's ``data`` object, with the repo split for it."""
    owner, name = github.repo.split("/", 1)
    fields = [f"query={query}", f"owner={owner}", f"name={name}"]
    fields += [f"{key}={value}" for key, value in variables.items()]
    args = ["api", "graphql"] + [item for field in fields for item in ("-f", field)]
    return obj(obj(json.loads(github.gh(*args))).get("data"))


def gate_reasons(github: GitHub, targets: Sequence[tuple[int, str]]) -> dict[int, tuple[str, int]]:
    """Gate reasons for many PRs from batched aliased GraphQL comment reads.

    ``comments(first: 100)`` is the same first-page window (and order) the
    per-PR REST read has always seen, so bodies, reason and count are
    unchanged. A failed batch, or a reply lacking a PR's comments, falls back
    to that PR's REST read, exactly as :func:`gate_reason` behaves today.
    """
    found: dict[int, tuple[str, int]] = {}
    unique = list(dict.fromkeys(targets))
    for start in range(0, len(unique), GATE_COMMENTS_PER_REQUEST):
        chunk = unique[start : start + GATE_COMMENTS_PER_REQUEST]
        try:
            query = _gate_comments_query([number for number, _ in chunk])
            repository = obj(_graphql(github, query).get("repository"))
        except GitHubError, ValueError:
            repository = {}
        for number, head in chunk:
            comments = obj(repository.get(f"pr{number}")).get("comments")
            if not isinstance(comments, Mapping):
                found[number] = gate_reason(github, number, head)
                continue
            bodies = [string(row, "body") for row in items(obj(comments).get("nodes"))]
            found[number] = _gate_reason_from_bodies(bodies, number, head)
    return found


def _pulls_from(repository: Obj) -> tuple[list[Obj], bool]:
    connection = obj(repository.get("pullRequests"))
    truncated = obj(connection.get("pageInfo")).get("hasNextPage") is True
    return items(connection.get("nodes")), truncated


def open_pulls(github: GitHub) -> tuple[list[Obj], bool]:
    """Every open pull request, and whether GitHub has more than the first page."""
    return _pulls_from(obj(_graphql(github, OPEN_PULLS).get("repository")))


def open_pulls_and_counts(
    github: GitHub, queries: tuple[str, str, str]
) -> tuple[list[Obj], bool, tuple[int, int, int]]:
    """Open pull requests and the created, merged and closed window counts.

    One GraphQL request: the open list plus three aliased searches. A count
    GitHub does not report reads as 0, like :func:`count` without a total.
    """
    created_query, merged_query, closed_query = queries
    data = _graphql(
        github,
        OPEN_PULLS_WITH_COUNTS,
        created=created_query,
        merged=merged_query,
        closed=closed_query,
    )
    rows, truncated = _pulls_from(obj(data.get("repository")))
    counts = (
        integer(obj(data.get("created")), "issueCount") or 0,
        integer(obj(data.get("merged")), "issueCount") or 0,
        integer(obj(data.get("closed")), "issueCount") or 0,
    )
    return rows, truncated, counts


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
    rows: Iterable[Obj],
    *,
    now: datetime,
    github: GitHub | None = None,
    gate: Mapping[int, tuple[str, int]] | None = None,
) -> tuple[Pull, ...]:
    """Classify open-PR nodes by blocker, oldest first within each blocker.

    Pass ``github`` to read each rejected PR's gate rejection per PR, or
    ``gate`` -- the reasons :func:`gate_reasons` already batched -- to add no
    reads at all. With neither, the gate reason stays empty, so a caller that
    only needs the grouping (``baste refill``) adds no per-PR comment reads.
    """
    found: list[Pull] = []
    for row in rows:
        number = integer(row, "number") or 0
        labels = _labels(row)
        mergeable = string(row, "mergeable")
        checks = _checks(row)
        blocker = blocker_of(labels, mergeable, checks)
        head = _head(row)
        if blocker == "gate-rejected" and gate is not None:
            reason, rejections = gate.get(number, ("", 0))
        elif github is not None and blocker == "gate-rejected":
            reason, rejections = gate_reason(github, number, head)
        else:
            reason, rejections = "", 0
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
                head=head,
                draft=row.get("isDraft") is True,
                gate_reason=reason,
                gate_rejections=rejections,
                approval_state=approval_state(row, head),
            )
        )
    found.sort(key=lambda pull: (BLOCKER_ORDER.index(pull.blocker), -pull.age_hours))
    return tuple(found)


def read(github: GitHub, *, now: datetime, since: datetime) -> Backlog:
    """The whole backlog in three reads: open list with window counts, one
    batched gate-comment read (none when no PR is gate-rejected), variables."""
    hours = max(1, round((now - since).total_seconds() / 3600))
    iso = since.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows, truncated, (created, merged, closed) = open_pulls_and_counts(
        github,
        (
            f"repo:{github.repo} is:pr created:>={iso}",
            f"repo:{github.repo} is:pr is:merged merged:>={iso}",
            f"repo:{github.repo} is:pr is:closed is:unmerged closed:>={iso}",
        ),
    )
    limits_now = limits(github)
    targets = [
        (integer(row, "number") or 0, _head(row))
        for row in rows
        if blocker_of(_labels(row), string(row, "mergeable"), _checks(row)) == "gate-rejected"
    ]
    found = list(classify_rows(rows, now=now, gate=gate_reasons(github, targets)))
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
