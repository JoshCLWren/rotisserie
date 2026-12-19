"""Bounded per-PR reads behind ``baste scorecard``.

One batched GraphQL read covers every sampled pull request: its commits (main
syncs and approval ancestry), its comments (trusted markers approving the
current commit) and its label timeline (entries onto
``factory:merge-conflict``). A GraphQL outage falls back to three REST
reads per PR. Any per-PR failure turns
that part of one PR into ``unknown`` and never invents a zero.
"""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from types import ModuleType

from rotisserie.factory_console import runtime
from rotisserie.factory_console.github import (
    JSON,
    GitHub,
    GitHubError,
    Obj,
    integer,
    items,
    obj,
    string,
)

LIST_LIMIT = 100
DETAIL_LIMIT = 12
MAX_WORKERS = 8
CONFLICT_LABEL = "factory:merge-conflict"
NODE = """
  pr{index}: pullRequest(number: {number}) {{
    headRefOid
    commits(last: 100) {{
      totalCount
      pageInfo {{ hasPreviousPage }}
      nodes {{ commit {{ oid message parents(first: 2) {{ totalCount }} }} }}
    }}
    comments(last: 100) {{
      totalCount
      pageInfo {{ hasPreviousPage }}
      nodes {{ body author {{ login }} authorAssociation }}
    }}
    timelineItems(itemTypes: [LABELED_EVENT], last: 100) {{
      totalCount
      pageInfo {{ hasPreviousPage }}
      nodes {{ ... on LabeledEvent {{ label {{ name }} }} }}
    }}
  }}"""


@dataclass(frozen=True)
class Commit:
    sha: str
    parents: int
    message: str

    @property
    def is_sync(self) -> bool:
        """A main sync: a merge commit, which a factory branch only makes from the base."""
        return self.parents >= 2 and self.message.splitlines()[0].startswith("Merge ")


@dataclass(frozen=True)
class Detail:
    number: int
    title: str
    syncs: int | None
    approvals: tuple[str, ...] | None
    invalidated: bool | None
    conflict_repairs: int | None
    capped: bool
    errors: tuple[str, ...]


def _reason(error: Exception) -> str:
    return str(error).strip() or error.__class__.__name__


def policy() -> ModuleType:
    return runtime.module("factory_review_policy")


def query(numbers: list[int]) -> str:
    nodes = "".join(NODE.format(index=index, number=number) for index, number in enumerate(numbers))
    return (
        "query($owner: String!, $name: String!) {\n"
        "  repository(owner: $owner, name: $name) {\n"
        f"{nodes}\n  }}\n}}"
    )


def _graphql(github: GitHub, numbers: list[int]) -> dict[str, Obj] | None:
    """One batched read, or ``None`` when GraphQL is unavailable for any reason."""
    owner, name = github.repo.split("/", 1)
    try:
        raw = github.gh(
            "api",
            "graphql",
            "-f",
            f"query={query(numbers)}",
            "-f",
            f"owner={owner}",
            "-f",
            f"name={name}",
        )
        repository = obj(
            obj(obj(json.loads(raw) if raw.strip() else {}).get("data")).get("repository")
        )
    except GitHubError, ValueError:
        return None
    if not repository:
        return None
    return {key: obj(value) for key, value in repository.items() if isinstance(value, dict)}


def _commits(github: GitHub, number: int) -> tuple[tuple[Commit, ...], bool, str]:
    try:
        rows = items(github.repo_api(f"pulls/{number}/commits?per_page=100"))
    except GitHubError as exc:
        return (), False, _reason(exc)
    return (
        tuple(
            Commit(
                sha=string(row, "sha"),
                parents=len(items(row.get("parents"))),
                message=string(obj(row.get("commit")), "message"),
            )
            for row in rows
        ),
        len(rows) >= LIST_LIMIT,
        "",
    )


def _approval_heads(github: GitHub, number: int) -> tuple[tuple[str, ...], bool, str]:
    try:
        rows = items(github.repo_api(f"issues/{number}/comments?per_page=100"))
    except GitHubError as exc:
        return (), False, _reason(exc)
    return _approved(rows, number), len(rows) >= LIST_LIMIT, ""


def _approved(rows: list[Obj], number: int) -> tuple[str, ...]:
    found: list[str] = []
    for body in policy().trusted_comment_bodies(rows):
        first = body.splitlines()[0] if body else ""
        marker = policy().parse_review_marker(first)
        if not marker or int(marker["pr"]) != number or marker["verdict"] != "approve":
            continue
        found.append(str(marker["head"]))
    return tuple(dict.fromkeys(found))


def _conflict_repairs(github: GitHub, number: int) -> tuple[int | None, bool, str]:
    try:
        rows = items(github.repo_api(f"issues/{number}/timeline?per_page=100"))
    except GitHubError as exc:
        return None, False, _reason(exc)
    return _labelled(rows), len(rows) >= LIST_LIMIT, ""


def _labelled(rows: list[Obj]) -> int:
    return sum(
        1
        for row in rows
        if string(row, "event") == "labeled"
        and string(obj(row.get("label")), "name") == CONFLICT_LABEL
    )


def invalidated(approvals: tuple[str, ...], seen: tuple[Commit, ...], head: str) -> bool | None:
    """Whether every commit after a still-earlier approval is a main sync.

    ``None`` means an approved head is not in the bounded commit list, so the
    answer is unknown rather than "no".
    """
    unknown = False
    for approved in approvals:
        if approved == head:
            continue
        index = next((i for i, commit in enumerate(seen) if commit.sha == approved), None)
        if index is None:
            unknown = True
            continue
        after = seen[index + 1 :]
        if after and all(commit.is_sync for commit in after):
            return True
    return None if unknown else False


def _rest_details(github: GitHub, pulls: list[Obj]) -> list[Detail]:
    def one(pull: Obj) -> Detail:
        number = integer(pull, "number") or 0
        head = string(obj(pull.get("head")), "sha").lower()
        seen, commits_capped, commit_error = _commits(github, number)
        approvals, comments_capped, approval_error = _approval_heads(github, number)
        repairs, capped, repair_error = _conflict_repairs(github, number)
        errors = tuple(text for text in (commit_error, approval_error, repair_error) if text)
        known_commits = not commit_error and not commits_capped
        known_comments = not approval_error and not comments_capped
        return Detail(
            number=number,
            title=string(pull, "title"),
            syncs=None if not known_commits else sum(1 for commit in seen if commit.is_sync),
            approvals=None if not known_comments else approvals,
            invalidated=(
                None
                if not known_commits or not known_comments
                else invalidated(approvals, seen, head)
            ),
            conflict_repairs=repairs,
            capped=capped,
            errors=errors,
        )

    workers = min(MAX_WORKERS, len(pulls))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(one, pulls))


def _login(row: Obj) -> str:
    """The login the shared review policy trusts.

    GraphQL spells the Actions identity ``github-actions``; REST spells it
    ``github-actions[bot]``, which is what ``trusted_comment_bodies`` checks.
    Without this normalization every factory marker on the GraphQL path was
    untrusted and approvals read as a false zero.
    """
    login = string(obj(row.get("author")), "login")
    return "github-actions[bot]" if login == "github-actions" else login


def _detail_from_graphql(pull: Obj, node: Obj) -> Detail:
    number = integer(pull, "number") or 0
    title = string(pull, "title")
    if not node:
        return Detail(number, title, None, None, None, None, False, ("no data returned",))
    head = string(node, "headRefOid").lower() or string(obj(pull.get("head")), "sha").lower()
    commits_conn = obj(node.get("commits"))
    commits_capped = obj(commits_conn.get("pageInfo")).get("hasPreviousPage") is True
    # GitHub returns pull-request commits oldest-first for both `last: N` and
    # REST `pulls/N/commits` (verified live against a sync-merge history and a
    # single-commit history). `invalidated()` walks forward from an approval.
    seen = tuple(
        Commit(
            sha=string(obj(row.get("commit")), "oid"),
            parents=integer(obj(obj(row.get("commit")).get("parents")), "totalCount") or 0,
            message=string(obj(row.get("commit")), "message"),
        )
        for row in items(commits_conn, "nodes")
    )
    comments_conn = obj(node.get("comments"))
    comments_capped = obj(comments_conn.get("pageInfo")).get("hasPreviousPage") is True
    rows: list[Obj] = [
        {
            "body": string(row, "body"),
            "user": {"login": _login(row)},
            "author_association": string(row, "authorAssociation"),
        }
        for row in items(comments_conn, "nodes")
    ]
    timeline = obj(node.get("timelineItems"))
    timeline_capped = obj(timeline.get("pageInfo")).get("hasPreviousPage") is True
    labels: list[Obj] = [
        {"event": "labeled", "label": {"name": string(obj(row.get("label")), "name")}}
        for row in items(timeline, "nodes")
    ]
    approvals = None if comments_capped else _approved(rows, number)
    return Detail(
        number=number,
        title=title,
        syncs=None if commits_capped else sum(1 for commit in seen if commit.is_sync),
        approvals=approvals,
        invalidated=(
            None if commits_capped or approvals is None else invalidated(approvals, seen, head)
        ),
        conflict_repairs=None if timeline_capped else _labelled(labels),
        capped=timeline_capped,
        errors=(),
    )


def details(github: GitHub, pulls: list[Obj]) -> list[Detail]:
    """Read the sample in one batched GraphQL call, else three REST reads per PR."""
    if not pulls:
        return []
    numbers = [integer(pull, "number") or 0 for pull in pulls]
    batch = _graphql(github, numbers)
    if batch is None:
        return _rest_details(github, pulls)
    return [
        _detail_from_graphql(pull, batch.get(f"pr{index}", {})) for index, pull in enumerate(pulls)
    ]


OLDEST = """
query($owner: String!, $name: String!) {
  repository(owner: $owner, name: $name) {
    oldestPulls: pullRequests(
      states: OPEN
      orderBy: {field: CREATED_AT, direction: ASC}
      first: 100
    ) {
      nodes { number title createdAt url headRefName labels(first: 50) { nodes { name } } }
    }
    oldestIssues: issues(
      states: OPEN
      orderBy: {field: CREATED_AT, direction: ASC}
      first: 100
    ) {
      nodes { number title createdAt url labels(first: 50) { nodes { name } } }
    }
  }
}
"""


@dataclass(frozen=True)
class OpenItems:
    pull: Obj | None
    issue: Obj | None
    pull_truncated: bool
    issue_truncated: bool


def factory_pull(pull: Obj) -> bool:
    """A factory PR: the factory labels it, or a worker branch names it."""
    labels = {string(label, "name") for label in items(pull, "labels")}
    head = string(obj(pull.get("head")), "ref")
    return any(name.startswith("factory") for name in labels) or head.startswith("factory/")


def _open_row(node: Obj, *, pull: bool) -> Obj:
    labels: list[JSON] = [
        {"name": string(item, "name")} for item in items(obj(node.get("labels")), "nodes")
    ]
    row: Obj = {
        "number": integer(node, "number"),
        "title": string(node, "title"),
        "created_at": string(node, "createdAt"),
        "html_url": string(node, "url"),
        "labels": labels,
    }
    if pull:
        row["head"] = {"ref": string(node, "headRefName")}
    return row


def oldest_open(github: GitHub) -> OpenItems | None:
    """The oldest open factory PR and oldest open issue in one GraphQL read."""
    owner, name = github.repo.split("/", 1)
    try:
        raw = github.gh(
            "api",
            "graphql",
            "-f",
            f"query={OLDEST}",
            "-f",
            f"owner={owner}",
            "-f",
            f"name={name}",
        )
        repository = obj(
            obj(obj(json.loads(raw) if raw.strip() else {}).get("data")).get("repository")
        )
    except GitHubError, ValueError:
        return None
    if not repository:
        return None
    pulls = [
        _open_row(row, pull=True) for row in items(obj(repository.get("oldestPulls")), "nodes")
    ]
    issues = [
        _open_row(row, pull=False) for row in items(obj(repository.get("oldestIssues")), "nodes")
    ]
    pull = next((row for row in pulls if factory_pull(row)), None)
    issue = issues[0] if issues else None
    return OpenItems(
        pull=pull,
        issue=issue,
        pull_truncated=len(pulls) >= LIST_LIMIT and pull is None,
        issue_truncated=len(issues) >= LIST_LIMIT and issue is None,
    )
