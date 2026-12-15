"""Why a pull request's checks fail, in one line each.

A review-feedback round cannot pass validation while the PR's own checks are
red. PR #5629 went through seven such rounds while its only failure was a
``cargo fmt --check`` diff. This reads the failing check runs on the PR's
head and pulls the first real error out of each job log.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import asdict, dataclass

import _rotisserie_native
from rotisserie.factory_console.github import (
    GitHub,
    GitHubError,
    Obj,
    integer,
    items,
    obj,
    string,
)

FAILED = ("failure", "timed_out", "startup_failure", "action_required")

# A check run in one of these statuses has not completed: it is still running,
# never evidence that a head is green. A missing status proves nothing.
PENDING_STATUSES = frozenset({"queued", "in_progress", "waiting", "requested", "pending"})


def _latest_by_name(rows: Sequence[Obj]) -> list[Obj]:
    """The newest run per name, in first-seen order (a re-run supersedes)."""
    newest: dict[str, Obj] = {}
    for run in rows:
        name = string(run, "name")
        if name not in newest or (integer(run, "id") or 0) > (integer(newest[name], "id") or 0):
            newest[name] = run
    return list(newest.values())


def latest_runs(github: GitHub, head: str) -> list[Obj]:
    """The newest check run per name on ``head`` (a re-run supersedes the old attempt)."""
    found: list[Obj] = []
    page = 1
    while True:
        rows = items(
            github.repo_api(f"commits/{head}/check-runs?per_page=100&page={page}"), "check_runs"
        )
        found.extend(rows)
        if len(rows) < 100:
            return _latest_by_name(found)
        page += 1


@dataclass(frozen=True)
class FailingCheck:
    name: str
    url: str
    kind: str  # formatting | compile | tests | other
    summary: str
    files: tuple[str, ...] = ()
    completed_at: str = ""  # ISO time the check run finished

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True)
class PendingCheck:
    name: str
    url: str
    status: str  # queued | in_progress | waiting | requested | pending

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def summarize_log(log: str) -> tuple[str, str, tuple[str, ...]]:
    """(kind, one-line summary, files) for the first real failure in a job log."""
    return _rotisserie_native.summarize_log(log)


def pr_head(github: GitHub, number: int) -> str:
    return string(obj(obj(github.repo_api(f"pulls/{number}")).get("head")), "sha")


def failing_checks(github: GitHub, number: int, *, read_logs: bool = True) -> list[FailingCheck]:
    """Failing check runs on the PR's current head, each with its first real error."""
    return failing_checks_at(github, pr_head(github, number), read_logs=read_logs)


def _pending_from_runs(runs: Sequence[Obj]) -> list[PendingCheck]:
    """Pending checks among ``runs`` (REST order), newest per name."""
    return [
        PendingCheck(string(run, "name"), string(run, "html_url"), string(run, "status"))
        for run in _latest_by_name(runs)
        if string(run, "status") in PENDING_STATUSES
    ]


def pending_checks_at(github: GitHub, head: str) -> list[PendingCheck]:
    """Check runs on ``head`` that have not completed yet, newest per name."""
    if not head:
        return []
    return _pending_from_runs(latest_runs(github, head))


def branch_head(github: GitHub, branch: str) -> str:
    return string(obj(obj(github.repo_api(f"branches/{branch}")).get("commit")), "sha")


def failing_checks_at(
    github: GitHub, head: str, *, read_logs: bool = True, run_ids: Sequence[int] = ()
) -> list[FailingCheck]:
    """Failing checks on one commit, each with its first real error.

    With ``run_ids``, only those workflow runs' jobs count: a branch's product
    CI, not factory workers that happen to run on the same commit.
    """
    if not head:
        return []
    if run_ids:
        runs = [
            job
            for run_id in run_ids
            for job in items(github.repo_api(f"actions/runs/{run_id}/jobs?per_page=100"), "jobs")
        ]
    else:
        # The same paged read `pending_checks_at` makes, newest run per name:
        # one fetch serves both, and a superseded attempt cannot fail a head
        # its newest run passed.
        runs = latest_runs(github, head)
    return _failing_from_runs(github, runs, read_logs=read_logs)


def _failing_from_runs(
    github: GitHub, runs: Sequence[Obj], *, read_logs: bool
) -> list[FailingCheck]:
    """Failing checks among ``runs`` in the given order, first per name wins."""
    found = []
    seen: set[str] = set()
    for run in runs:
        if string(run, "conclusion") not in FAILED:
            continue
        name = string(run, "name")
        if name in seen:
            continue
        seen.add(name)
        kind, summary = "other", "the check failed; see its log"
        files: tuple[str, ...] = ()
        job = integer(run, "id")
        if read_logs and job is not None:
            try:
                kind, summary, files = summarize_log(
                    github.text(f"actions/jobs/{job}/logs", final="completed")
                )
            except GitHubError:
                pass
        found.append(
            FailingCheck(
                name,
                string(run, "html_url"),
                kind,
                summary,
                files,
                string(run, "completed_at"),
            )
        )
    return found


_PR_CHECKS_QUERY = (
    "query($owner: String!, $name: String!, $number: Int!) {\n"
    "  repository(owner: $owner, name: $name) {\n"
    "    pullRequest(number: $number) {\n"
    "      headRefOid\n"
    "      commits(last: 1) {\n"
    "        nodes {\n"
    "          commit {\n"
    "            oid\n"
    "            checkSuites(first: 100) {\n"
    "              pageInfo { hasNextPage }\n"
    "              nodes {\n"
    "                checkRuns(first: 100) {\n"
    "                  pageInfo { hasNextPage }\n"
    "                  nodes { databaseId name status conclusion detailsUrl completedAt }\n"
    "                }\n"
    "              }\n"
    "            }\n"
    "          }\n"
    "        }\n"
    "      }\n"
    "    }\n"
    "  }\n"
    "}\n"
)


def _map_check_run(node: Obj) -> Obj | None:
    """One GraphQL check run as the REST-shaped row the readers above use."""
    run_id = integer(node, "databaseId")
    name = string(node, "name")
    url = string(node, "detailsUrl")
    if run_id is None or not name or not url:
        return None
    return {
        "id": run_id,
        "name": name,
        "status": string(node, "status").lower(),
        "conclusion": string(node, "conclusion").lower(),
        "html_url": url,
        "completed_at": string(node, "completedAt"),
    }


def _pr_check_runs_graphql(github: GitHub, number: int) -> list[Obj] | None:
    """Every check run on a pull request's head commit, newest first, in one call.

    ``None`` whenever the reply is missing, malformed, or incomplete: the
    suites or any suite's runs must fit the queried window
    (``hasNextPage`` false throughout), so a head with more check suites
    than the window falls back to the REST reads instead of truncating.
    Rows come back in REST list order (check-run id descending), which is
    the order the failing window and the latest-per-name pending list
    were built from.
    """
    owner, name = github.repo.split("/", 1)
    fields = [
        f"query={_PR_CHECKS_QUERY}",
        f"owner={owner}",
        f"name={name}",
        f"number={number}",
    ]
    args = ["api", "graphql"] + [item for field in fields for item in ("-f", field)]
    try:
        data = obj(obj(json.loads(github.gh(*args))).get("data"))
    except GitHubError, ValueError:
        return None
    pull = obj(obj(data.get("repository")).get("pullRequest"))
    commits = items(obj(pull.get("commits")).get("nodes"))
    if len(commits) != 1:
        return None
    commit = obj(commits[0].get("commit"))
    if not string(commit, "oid"):
        return None
    suites = commit.get("checkSuites")
    if not isinstance(suites, dict) or obj(suites.get("pageInfo")).get("hasNextPage") is not False:
        return None
    runs: list[Obj] = []
    for suite in items(suites.get("nodes")):
        check_runs = suite.get("checkRuns")
        if not isinstance(check_runs, dict):
            return None
        if obj(check_runs.get("pageInfo")).get("hasNextPage") is not False:
            return None
        for node in items(check_runs.get("nodes")):
            mapped = _map_check_run(node)
            if mapped is None:
                return None
            runs.append(mapped)
    runs.sort(key=lambda run: integer(run, "id") or 0, reverse=True)
    return runs


def pr_checks(
    github: GitHub, number: int, *, read_logs: bool = True
) -> tuple[list[FailingCheck], list[PendingCheck]]:
    """A pull request's failing and pending checks from one batched read.

    The GraphQL read replaces the head lookup, the failing checks' check-runs
    read, and the pending checks' repeated paged read (job logs are still
    read per failing check, as before). Any GraphQL failure or incomplete
    window falls back to exactly those REST reads. Both paths decide
    failing and pending from the newest run per name, so a superseded
    attempt cannot fail a head its newest run passed.
    """
    runs = _pr_check_runs_graphql(github, number)
    if runs is None:
        head = pr_head(github, number)
        return (
            failing_checks_at(github, head, read_logs=read_logs),
            pending_checks_at(github, head),
        )
    return (
        _failing_from_runs(github, _latest_by_name(runs), read_logs=read_logs),
        _pending_from_runs(runs),
    )
