"""Why a pull request's checks fail, in one line each.

A review-feedback round cannot pass validation while the PR's own checks are
red. PR #5629 went through seven such rounds while its only failure was a
``cargo fmt --check`` diff. This reads the failing check runs on the PR's
head and pulls the first real error out of each job log.
"""

from __future__ import annotations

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


def latest_runs(github: GitHub, head: str) -> list[Obj]:
    """The newest check run per name on ``head`` (a re-run supersedes the old attempt)."""
    newest: dict[str, Obj] = {}
    page = 1
    while True:
        rows = items(
            github.repo_api(f"commits/{head}/check-runs?per_page=100&page={page}"), "check_runs"
        )
        for run in rows:
            name = string(run, "name")
            if name not in newest or (integer(run, "id") or 0) > (integer(newest[name], "id") or 0):
                newest[name] = run
        if len(rows) < 100:
            return list(newest.values())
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


def pending_checks_at(github: GitHub, head: str) -> list[PendingCheck]:
    """Check runs on ``head`` that have not completed yet, newest per name."""
    if not head:
        return []
    return [
        PendingCheck(string(run, "name"), string(run, "html_url"), string(run, "status"))
        for run in latest_runs(github, head)
        if string(run, "status") in PENDING_STATUSES
    ]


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
