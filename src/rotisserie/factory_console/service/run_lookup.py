"""Workflow-run reads for one report, each endpoint fetched once.

The main-inheritance pass asks for the same run, the same workflow's branch
runs and the same run's jobs once per failing check name. Without this,
two failing checks from one workflow paid for the workflow-runs listing
twice and the candidate run's job list once per name. A failed read is
never cached, so a caller retrying sees the error again, not a stored
absence.
"""

from __future__ import annotations

from rotisserie.factory_console.github import GitHub, Obj, integer, items, obj


class RunLookup:
    """One report's workflow/run/job reads, memoized by endpoint identity."""

    def __init__(self, github: GitHub) -> None:
        self.github = github
        self._workflow_by_run: dict[str, int | None] = {}
        self._branch_runs: dict[tuple[int, str], list[Obj]] = {}
        self._jobs_by_run: dict[int, list[Obj]] = {}

    def workflow_id(self, run_id: str) -> int | None:
        """The workflow a run belongs to, fetched once per run."""
        if run_id not in self._workflow_by_run:
            self._workflow_by_run[run_id] = integer(
                obj(self.github.repo_api(f"actions/runs/{run_id}")), "workflow_id"
            )
        return self._workflow_by_run[run_id]

    def branch_runs(self, workflow_id: int, branch: str) -> list[Obj]:
        """Completed runs of one workflow on one branch, fetched once."""
        key = (workflow_id, branch)
        if key not in self._branch_runs:
            self._branch_runs[key] = items(
                self.github.repo_api(
                    f"actions/workflows/{workflow_id}/runs?branch={branch}"
                    "&status=completed&per_page=10"
                ),
                "workflow_runs",
            )
        return self._branch_runs[key]

    def jobs(self, run_id: int) -> list[Obj]:
        """One run's jobs, fetched once per run."""
        if run_id not in self._jobs_by_run:
            self._jobs_by_run[run_id] = items(
                self.github.repo_api(f"actions/runs/{run_id}/jobs?per_page=100"), "jobs"
            )
        return self._jobs_by_run[run_id]
