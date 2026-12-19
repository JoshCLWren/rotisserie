"""Which open pull requests are ready to merge into ``main``, honestly counted.

A coordinator merging by hand needs one classification of every open PR:
ready (base is ``main``, not a draft, GitHub calls it mergeable, and every
check run on its current commit completed green with a successful ``CI Summary``
conclusion), pending, failed, conflicting, draft, or
stacked on a non-``main`` base (never ready for a ``main`` merge).

Fetch strategy, bounded and batched -- no per-PR storm:

- one GraphQL read lists the first 100 open PRs with the cheap fields
  (``baseRefName``, ``isDraft``, ``mergeable``, head SHA, rollup state);
- PRs already excluded by stacked base, draft or conflict need no detail;
- the rest are verified in aliased GraphQL batches of
  :data:`READINESS_PER_REQUEST` PRs each reading that PR's head-commit
  check runs, so 100 open PRs cost at most 1 + 10 GraphQL requests. A batch
  that fails or overflows its window falls back to the existing per-PR
  check-runs reads for just the affected PRs.

Detail verified against a different head than the enumeration saw (the PR
moved between the two reads) is discarded: readiness evidence belongs to
an exact SHA, and an unverified PR is ``pending``, never ``ready``.

Read-only. Callers render the result; nothing here writes.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from rotisserie.factory_console.github import (
    GitHub,
    GitHubError,
    Obj,
    integer,
    items,
    obj,
    string,
)
from rotisserie.factory_console.service import checks as check_runs

CI_SUMMARY = "CI Summary"
READINESS_PER_REQUEST = 10
FAILED_ROLLUP = frozenset({"FAILURE", "ERROR"})
# Completed conclusions that neither pass nor fail a head.
PASSING_SILENT = frozenset({"skipped", "neutral"})
CLASS_ORDER = ("ready", "pending", "failed", "conflicting", "draft", "stacked")
CLASS_TEXT = {
    "ready": "ready to merge",
    "pending": "checks or mergeability still pending",
    "failed": "checks failing",
    "conflicting": "conflicting with main",
    "draft": "draft",
    "stacked": "stacked on a base other than main",
}

_OPEN_QUERY = (
    "query($owner: String!, $name: String!) {\n"
    "  repository(owner: $owner, name: $name) {\n"
    "    pullRequests(first: 100, states: OPEN, orderBy: {field: CREATED_AT, direction: ASC}) {\n"
    "      totalCount pageInfo { hasNextPage }\n"
    "      nodes { number title url isDraft mergeable baseRefName headRefOid\n"
    "        commits(last: 1) { nodes { commit { statusCheckRollup { state } } } } }\n"
    "    }\n"
    "  }\n"
    "}\n"
)
_DETAIL_FIELDS = (
    "headRefOid baseRefName isDraft mergeable "
    "commits(last: 1) { nodes { commit { oid "
    "checkSuites(first: 100) { pageInfo { hasNextPage } nodes { "
    "checkRuns(first: 100) { pageInfo { hasNextPage } "
    "nodes { databaseId name status conclusion } } } } } } }"
)


@dataclass(frozen=True)
class CheckCounts:
    passed: int = 0
    failed: int = 0
    pending: int = 0

    def to_dict(self) -> dict[str, int]:
        return {"pass": self.passed, "fail": self.failed, "pending": self.pending}


@dataclass(frozen=True)
class ReadyPull:
    number: int
    title: str
    url: str
    base: str
    head: str
    mergeable: str
    draft: bool
    readiness: str
    checks_rollup: str = ""
    counts: CheckCounts | None = None
    ci_summary: str = ""  # conclusion of the CI Summary run, "" when none ran

    @property
    def head_short(self) -> str:
        return self.head[:8]

    def to_dict(self) -> dict[str, object]:
        return {
            "number": self.number,
            "title": self.title,
            "url": self.url,
            "base": self.base,
            "head": self.head,
            "head_short": self.head_short,
            "mergeable": self.mergeable,
            "draft": self.draft,
            "readiness": self.readiness,
            "checks_rollup": self.checks_rollup,
            "check_counts": self.counts.to_dict() if self.counts else None,
            "ci_summary": self.ci_summary,
        }


@dataclass(frozen=True)
class ReadyReport:
    pulls: tuple[ReadyPull, ...]
    truncated: bool = False
    detail_batches: int = 0

    @property
    def by_class(self) -> dict[str, int]:
        counted = Counter(pull.readiness for pull in self.pulls)
        return {name: counted.get(name, 0) for name in CLASS_ORDER}

    @property
    def ready(self) -> tuple[ReadyPull, ...]:
        return tuple(pull for pull in self.pulls if pull.readiness == "ready")

    def to_dict(self) -> dict[str, object]:
        return {
            "open": len(self.pulls),
            "truncated": self.truncated,
            "detail_batches": self.detail_batches,
            "by_class": self.by_class,
            "ready_count": len(self.ready),
            "ready": [pull.to_dict() for pull in self.ready],
            "pulls": [pull.to_dict() for pull in self.pulls],
        }


def classify(
    *,
    base: str,
    draft: bool,
    mergeable: str,
    rollup: str = "",
    counts: CheckCounts | None = None,
    ci_summary: str = "",
) -> str:
    """One readiness class. Precedence stops at the first thing that blocks a merge.

    ``counts=None`` means the detailed check read was unavailable for this
    PR: a failing rollup is still ``failed`` evidence, but a green rollup
    without verified per-run counts is only ``pending`` -- never claimed
    ready on the aggregate alone.
    """
    if base != "main":
        return "stacked"
    if draft:
        return "draft"
    if mergeable == "CONFLICTING":
        return "conflicting"
    if counts is None:
        return "failed" if rollup in FAILED_ROLLUP else "pending"
    # Failing or running checks are the blocker even while GitHub has not
    # computed mergeability yet (``UNKNOWN``): naming them pending would
    # hide real failures from the counts.
    if counts.failed:
        return "failed"
    if counts.pending:
        return "pending"
    if mergeable != "MERGEABLE":
        return "pending"
    if ci_summary and ci_summary != "SUCCESS":
        return "failed" if ci_summary.lower() in check_runs.FAILED else "pending"
    if not ci_summary:
        # No CI Summary run on this head yet: "all checks pass including
        # CI Summary" is not proven, so this is pending, not ready.
        return "pending"
    if not counts.passed:
        return "pending"
    return "ready"


def summarize_runs(runs: Sequence[Obj]) -> tuple[CheckCounts, str]:
    """(pass/fail/pending counts, CI Summary conclusion) over the newest run per name."""
    passed = failed = pending = 0
    ci_summary = ""
    for run in check_runs._latest_by_name(list(runs)):
        status = string(run, "status").lower()
        conclusion = string(run, "conclusion").lower()
        if string(run, "name") == CI_SUMMARY:
            ci_summary = conclusion.upper()
        if status in check_runs.PENDING_STATUSES:
            pending += 1
        elif status != "completed":
            pending += 1
        elif conclusion == "success":
            passed += 1
        elif conclusion in check_runs.FAILED or conclusion == "cancelled":
            failed += 1
        elif conclusion in PASSING_SILENT:
            continue
        else:
            pending += 1
    return CheckCounts(passed, failed, pending), ci_summary


def _graphql(github: GitHub, query: str) -> Obj:
    """One GraphQL request's ``data`` object, with the repo split for it."""
    owner, name = github.repo.split("/", 1)
    fields = [f"query={query}", f"owner={owner}", f"name={name}"]
    args = ["api", "graphql"] + [item for field in fields for item in ("-f", field)]
    return obj(obj(json.loads(github.gh(*args))).get("data"))


def _rollup(row: Obj) -> str:
    nodes = items(obj(row.get("commits")).get("nodes"))
    commit = obj(nodes[0].get("commit")) if nodes else {}
    return string(obj(commit.get("statusCheckRollup")), "state")


def _detail_query(numbers: Sequence[int]) -> str:
    aliases = "".join(
        f"    pr{number}: pullRequest(number: {number}) {{ {_DETAIL_FIELDS} }}\n"
        for number in numbers
    )
    head = "query($owner: String!, $name: String!) {\n  repository(owner: $owner, name: $name) {\n"
    return head + aliases + "  }\n}\n"


@dataclass
class _Detail:
    runs: list[Obj] | None = None  # REST-shaped check runs, newest per name applied later
    head: str = ""

    def summarized(self) -> tuple[CheckCounts, str] | None:
        if self.runs is None:
            return None
        return summarize_runs(self.runs)


def _runs_from_detail(detail: Obj) -> _Detail | None:
    """Check runs from one aliased detail node, or None when the reply is incomplete."""
    commits = items(obj(detail.get("commits")).get("nodes"))
    if len(commits) != 1:
        return None
    commit = obj(commits[0].get("commit"))
    head = string(commit, "oid").lower()
    if not head:
        return None
    suites = commit.get("checkSuites")
    if not isinstance(suites, dict) or obj(suites.get("pageInfo")).get("hasNextPage") is not False:
        return None
    runs: list[Obj] = []
    for suite in items(suites.get("nodes")):
        check_nodes = suite.get("checkRuns")
        if not isinstance(check_nodes, dict):
            return None
        if obj(check_nodes.get("pageInfo")).get("hasNextPage") is not False:
            return None
        for node in items(check_nodes.get("nodes")):
            name = string(node, "name")
            if not name:
                continue
            runs.append(
                {
                    "id": integer(node, "databaseId") or 0,
                    "name": name,
                    "status": string(node, "status").lower(),
                    "conclusion": string(node, "conclusion").lower(),
                }
            )
    return _Detail(runs=runs, head=head)


def _fallback_detail(github: GitHub, head: str) -> _Detail | None:
    """The existing per-PR REST read at the enumerated head, for one PR a batch missed.

    Pinned to ``head`` so the evidence stays bound to the exact SHA the
    classification enumerated, even if the PR moved meanwhile.
    """
    if not head:
        return None
    try:
        runs = check_runs.latest_runs(github, head)
    except GitHubError, ValueError:
        return None
    return _Detail(runs=list(runs), head=head)


def _details_for(
    github: GitHub, candidates: Sequence[tuple[int, str]]
) -> tuple[dict[int, _Detail], int]:
    """Verified check runs per candidate PR, batched ten to a request."""
    found: dict[int, _Detail] = {}
    batches = 0
    for start in range(0, len(candidates), READINESS_PER_REQUEST):
        chunk = candidates[start : start + READINESS_PER_REQUEST]
        batches += 1
        try:
            repository = obj(
                _graphql(github, _detail_query([n for n, _ in chunk])).get("repository")
            )
        except GitHubError, ValueError:
            repository = {}
        for number, head in chunk:
            node = repository.get(f"pr{number}")
            detail = _runs_from_detail(obj(node)) if isinstance(node, Mapping) else None
            if detail is None or (head and detail.head != head):
                detail = None
            if detail is None:
                detail = _fallback_detail(github, head)
            if detail is not None:
                found[number] = detail
    return found, batches


def read(github: GitHub) -> ReadyReport:
    """Every open PR classified by merge readiness in a bounded set of reads."""
    repository = obj(_graphql(github, _OPEN_QUERY).get("repository"))
    connection = obj(repository.get("pullRequests"))
    truncated = obj(connection.get("pageInfo")).get("hasNextPage") is True
    rows = items(connection.get("nodes"))
    candidates: list[tuple[int, str]] = []
    for row in rows:
        if (
            string(row, "baseRefName") == "main"
            and row.get("isDraft") is not True
            and string(row, "mergeable") != "CONFLICTING"
        ):
            candidates.append((integer(row, "number") or 0, string(row, "headRefOid").lower()))
    details, batches = _details_for(github, candidates)
    pulls: list[ReadyPull] = []
    for row in rows:
        number = integer(row, "number") or 0
        detail = details.get(number)
        summarized = detail.summarized() if detail else None
        counts, ci_summary = summarized if summarized else (None, "")
        pulls.append(
            ReadyPull(
                number=number,
                title=string(row, "title"),
                url=string(row, "url"),
                base=string(row, "baseRefName"),
                head=string(row, "headRefOid").lower(),
                mergeable=string(row, "mergeable"),
                draft=row.get("isDraft") is True,
                readiness=classify(
                    base=string(row, "baseRefName"),
                    draft=row.get("isDraft") is True,
                    mergeable=string(row, "mergeable"),
                    rollup=_rollup(row),
                    counts=counts,
                    ci_summary=ci_summary,
                ),
                checks_rollup=_rollup(row),
                counts=counts,
                ci_summary=ci_summary,
            )
        )
    pulls.sort(key=lambda pull: (CLASS_ORDER.index(pull.readiness), pull.number))
    return ReadyReport(pulls=tuple(pulls), truncated=truncated, detail_batches=batches)
