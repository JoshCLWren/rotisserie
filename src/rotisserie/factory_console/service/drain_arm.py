"""``baste drain`` execute mode: arm approved pull requests, bounded per PR.

The plan in ``drain.py`` decides; this module performs the writes it names: a
re-run for cancelled or missing checks, one atomic label replacement, and
``gh pr merge --auto`` pinned to the planned head. It never merges directly and
never uses ``--admin``. Each pull request is bounded and isolated, so one
error is reported and the rest continue.
"""

from __future__ import annotations

from rotisserie.factory_console.github import (
    GitHub,
    GitHubError,
    GitHubTimeoutError,
    integer,
    items,
    obj,
    string,
)
from rotisserie.factory_console.service.drain import (
    EXECUTE_SECONDS,
    RERUN,
    RERUN_CONCLUSIONS,
    Action,
    Candidate,
    Plan,
    armed_labels,
)


def _rerun(github: GitHub, candidate: Candidate) -> tuple[str, bool]:
    """Request a re-run for the cancelled/missing checks. ``(text, ok)``."""
    ids = candidate.checks.rerun_ids
    if not ids:
        try:
            ids = _rerun_fallback(github, candidate.head)
        except GitHubError as exc:
            return f"re-run unavailable: {exc}", True
    if not ids:
        return "no workflow run to re-run", True
    done: list[int] = []
    for run_id in ids:
        try:
            github.gh("run", "rerun", str(run_id), "--repo", github.repo)
        except GitHubError as exc:
            return f"re-run {run_id} failed: {exc}", False
        done.append(run_id)
    return f"re-ran {', '.join(str(run_id) for run_id in done)}", True


def _rerun_fallback(github: GitHub, head: str) -> tuple[int, ...]:
    """The newest unfinished/failed workflow run per workflow at ``head``."""
    rows = items(github.repo_api(f"actions/runs?head_sha={head}&per_page=100"), "workflow_runs")
    seen: set[str] = set()
    ids: list[int] = []
    for row in rows:
        if string(row, "conclusion") not in RERUN_CONCLUSIONS:
            continue
        name = string(row, "name") or string(row, "path")
        if name in seen:
            continue
        seen.add(name)
        run_id = integer(row, "id")
        if run_id:
            ids.append(run_id)
    return tuple(ids)


def _verify(github: GitHub, number: int) -> str:
    """Read the pull request once after arming: attached request, or merged."""
    live = obj(github.repo_api(f"pulls/{number}"))
    if live.get("merged") is True:
        return "merged"
    auto = live.get("auto_merge")
    if isinstance(auto, dict):
        return f"armed auto-merge ({string(auto, 'merge_method') or 'unknown method'})"
    return f"not armed (state {string(live, 'state') or 'unknown'})"


def _arm(github: GitHub, candidate: Candidate) -> Action:
    """Re-check, re-run if needed, rewrite labels, arm auto-merge, verify once."""
    live = obj(github.repo_api(f"pulls/{candidate.pr}"))
    head = string(obj(live.get("head")), "sha")
    state = string(live, "state")
    if state != "open" or head != candidate.head:
        return Action(
            candidate.pr,
            False,
            f"PR #{candidate.pr}: changed since the plan (state {state or 'unknown'}, "
            f"head {head[:10] or 'unknown'}); re-run drain",
        )
    if live.get("mergeable") is not True:
        return Action(
            candidate.pr, False, f"PR #{candidate.pr}: GitHub no longer says it is mergeable"
        )
    labels = tuple(name for name in (string(row, "name") for row in items(live, "labels")) if name)

    rerun = ""
    if candidate.verdict == RERUN:
        rerun, ok = _rerun(github, candidate)
        if not ok:
            return Action(candidate.pr, False, f"PR #{candidate.pr}: {rerun}", rerun=rerun)

    github.replace_labels(candidate.pr, armed_labels(labels))
    github.gh(
        "pr",
        "merge",
        str(candidate.pr),
        "--repo",
        github.repo,
        "--squash",
        "--match-head-commit",
        candidate.head,
        "--auto",
    )
    verified = _verify(github, candidate.pr)
    armed = verified.startswith(("armed", "merged"))
    return Action(
        candidate.pr,
        armed,
        f"PR #{candidate.pr}: {verified}",
        rerun=rerun,
        armed=armed,
        verified=verified,
    )


def execute(github: GitHub, found: Plan) -> tuple[Action, ...]:
    """Arm every armable pull request, bounded per PR; one error never aborts the batch."""
    actions: list[Action] = []
    for candidate in found.armable:
        try:
            with github.bounded(EXECUTE_SECONDS):
                actions.append(_arm(github, candidate))
        except GitHubTimeoutError as exc:
            actions.append(Action(candidate.pr, False, f"PR #{candidate.pr}: timed out ({exc})"))
        except GitHubError as exc:
            actions.append(Action(candidate.pr, False, f"PR #{candidate.pr}: {exc}"))
    return tuple(actions)
