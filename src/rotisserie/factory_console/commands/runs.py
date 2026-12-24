from __future__ import annotations

import argparse
import re

from rotisserie.factory_console.commands._shared import EXIT_OK, Command, Outcome, _common
from rotisserie.factory_console.commands.status import parse_since
from rotisserie.factory_console.context import Context, UsageError
from rotisserie.factory_console.service import ci_job_stats, ci_stats, claimops, workflow_runs
from rotisserie.factory_console.tracker import Result
from rotisserie.factory_console.ui import duration, local_time


def cmd_runs(context: Context, arguments: argparse.Namespace) -> Outcome:
    what = getattr(arguments, "what", None)
    if not what:
        return _cmd_workflow_runs(context, arguments)
    _, number = claimops.parse_target(what)
    limit = 5 if getattr(arguments, "limit", None) is None else int(arguments.limit)
    if not 1 <= limit <= 20:
        raise UsageError("--limit must be between 1 and 20")
    rows = claimops.item_runs(context.github, number, limit=limit)
    console = context.console
    console.heading(f"Label claim controller runs for {arguments.what}")
    for row in rows:
        row["result"] = claimops.run_result(context.github, row)
        outcome = row["result"] if isinstance(row["result"], dict) else {}
        verdict = outcome.get("status") or outcome.get("result") or row.get("conclusion")
        reason = outcome.get("reason") or outcome.get("error") or ""
        failed = outcome.get("failed_request")
        detail = f"{reason} ({failed})" if failed else str(reason)
        console.line(
            f"  {row.get('created_at')} {row.get('event')} by {row.get('actor')}: "
            f"{verdict}{' - ' + detail if detail else ''}"
        )
        console.line(f"    {row.get('url')}")
    if not rows:
        console.line("  No controller run for this item in the last 50 runs.")
    comment = claimops.status_comment(context.github, number)
    data: dict[str, object] = {"target": arguments.what, "runs": rows, "status_comment": comment}
    return Outcome(Result.COMPLETED, EXIT_OK, data)


def _cmd_workflow_runs(context: Context, arguments: argparse.Namespace) -> Outcome:
    """``baste runs`` with no item: workflow runs in this repository since a time."""
    console = context.console
    now = context.clock.now()
    try:
        since = parse_since(str(getattr(arguments, "since", None) or "24h"), now)
    except UsageError:
        raise UsageError("--since takes 24h, 3d, 90m or a date like 2026-11-21T22:00") from None
    if since > now:
        raise UsageError("--since must start before now")
    limit = (
        workflow_runs.DEFAULT_LIMIT
        if getattr(arguments, "limit", None) is None
        else int(arguments.limit)
    )
    status = getattr(arguments, "status", None) or None
    workflow = getattr(arguments, "workflow", None) or None
    if workflow and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", workflow):
        raise UsageError("--workflow takes a workflow file or id, e.g. ci.yml")
    try:
        rows = workflow_runs.list_runs(
            context.github, since=since, limit=limit, status=status, workflow=workflow
        )
    except ValueError as exc:
        raise UsageError(str(exc)) from None
    scope = f" in {workflow}" if workflow else ""
    scope += f" with status {status}" if status else ""
    console.heading(
        f"Workflow runs{scope} in {context.repo} since {local_time(since)}: {len(rows)} shown"
    )
    for row in rows:
        verdict = row.conclusion or row.status
        if row.status != "completed":
            verdict = f"{row.status} (still running)"
        took = f" · {duration(row.duration_seconds)}" if row.duration_seconds is not None else ""
        head = f"{row.branch or '?'}@{row.head_sha[:8]}" if row.head_sha else row.branch or "?"
        when = local_time(workflow_runs.moment(row.created_at))
        console.line(f"  {row.id} {row.workflow} ({row.event}) {verdict} · {head}{took} · {when}")
        if row.title:
            console.line(f"    {row.title}")
        console.link("    Run", row.url)
    if not rows:
        console.line("  No workflow runs were created in this window.")
        console.line("  👉 Next: baste runs --since 7d")
    data: dict[str, object] = {
        "since": since.isoformat(),
        "status": status,
        "workflow": workflow,
        "limit": limit,
        "count": len(rows),
        "runs": [row.to_dict() for row in rows],
    }
    return Outcome(Result.COMPLETED, EXIT_OK, data)


def _metric_text(summary: ci_stats.MetricSummary) -> str:
    """One metric as ``median X · p90 Y (n=Z)``, or ``n/a`` when unsampled."""
    if summary.median_seconds is None or summary.p90_seconds is None:
        return f"n/a (n={summary.n})"
    return (
        f"median {duration(summary.median_seconds)} · "
        f"p90 {duration(summary.p90_seconds)} (n={summary.n})"
    )


def cmd_ci_stats(context: Context, arguments: argparse.Namespace) -> Outcome:
    """``baste ci-stats``: timing statistics over recent successful runs (read-only)."""
    console = context.console
    now = context.clock.now()
    since_raw = getattr(arguments, "since", None) or None
    since = None
    if since_raw:
        try:
            since = parse_since(str(since_raw), now)
        except UsageError:
            raise UsageError("--since takes 24h, 3d, 90m or a date like 2026-11-21T22:00") from None
        if since > now:
            raise UsageError("--since must start before now")
    limit = (
        ci_stats.DEFAULT_LIMIT
        if getattr(arguments, "limit", None) is None
        else int(arguments.limit)
    )
    workflow = getattr(arguments, "workflow", None) or "ci.yml"
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", workflow):
        raise UsageError("--workflow takes a workflow file or id, e.g. ci.yml")
    events = tuple(getattr(arguments, "event", None) or ())
    branches = tuple(getattr(arguments, "branch", None) or ())
    try:
        stats = ci_stats.compute_stats(
            context.github,
            workflow=workflow,
            limit=limit,
            since=since,
            events=events,
            branches=branches,
        )
    except ValueError as exc:
        raise UsageError(str(exc)) from None
    filter_parts: list[str] = []
    if stats.events:
        filter_parts.append(f"event={','.join(stats.events)}")
    if stats.branches:
        filter_parts.append(f"branch={','.join(stats.branches)}")
    filter_text = f" ({'; '.join(filter_parts)})" if filter_parts else ""
    console.heading(
        f"CI timing stats for {workflow} in {context.repo}: "
        f"{stats.sampled} successful runs{filter_text}"
    )
    if not stats.sampled:
        console.line("  No successful first-attempt runs matched this sample.")
        console.line("  👉 Next: baste ci-stats --limit 100")
    else:
        runner = stats.runner_minutes
        runner_text = (
            "n/a"
            if runner.median_seconds is None or runner.p90_seconds is None
            else (
                f"median {runner.median_seconds / 60:.1f}m · "
                f"p90 {runner.p90_seconds / 60:.1f}m (n={runner.n})"
            )
        )
        rows: list[tuple[str, str]] = [
            ("Wall (created to updated)", _metric_text(stats.wall)),
            ("Queue to first job", _metric_text(stats.queue)),
        ]
        if stats.critical_path_needs_graph.n:
            rows.append(
                ("Critical path (needs graph)", _metric_text(stats.critical_path_needs_graph))
            )
        if stats.critical_path_longest_single_job.n:
            rows.append(
                (
                    "Critical path (longest job)",
                    _metric_text(stats.critical_path_longest_single_job),
                )
            )
        rows.append(("Residual ready-gaps", _metric_text(stats.residual)))
        rows.append(("Runner-minutes (sum of jobs)", runner_text))
        console.fields(rows)
        if stats.jobs:
            console.line("  Longest jobs by median duration:")
            for job in stats.jobs[: ci_job_stats.TOP_JOB_COUNT]:
                queue_text = (
                    f" · queue median {duration(job.queue_wait_median_seconds)}"
                    if job.queue_wait_median_seconds is not None
                    else ""
                )
                console.line(
                    f"    {job.name}: median {duration(job.median_seconds)} · "
                    f"in {job.runs}/{stats.decomposed} runs ({job.share:.0%}){queue_text}"
                )
        console.line()
        console.line(
            f"  Sample window: {local_time(workflow_runs.moment(stats.window_start))} to "
            f"{local_time(workflow_runs.moment(stats.window_end))} "
            f"(run ids {stats.run_ids[-1]}..{stats.run_ids[0]})"
        )
        if stats.concurrent_median is not None:
            console.line(
                f"  Concurrent sampled runs at creation (median): {stats.concurrent_median:.0f}"
            )
        if stats.concurrency is not None:
            hist = stats.concurrency
            shares = " / ".join(f"{share:.1f}%" for share in hist.time_share_percent)
            console.line(f"  Concurrency over sampled runs (max {hist.max_concurrent} active):")
            console.line(f"    Time at 0/1/2/3/4/5/6+ active: {shares}")
            console.line(f"    Starts while ≥6 already active: {hist.starts_at_or_above_cap}")
            if hist.censored_runs:
                console.note(
                    f"{hist.censored_runs} in-flight sampled run(s) censored at the latest "
                    "sampled timestamp; late-window concurrency is a floor."
                )
        if stats.excluded_from_decomposition:
            console.warn(
                f"{stats.excluded_from_decomposition} run(s) excluded from decomposition "
                "(missing or unfetchable jobs)"
            )
        if stats.critical_path_basis == "mixed":
            console.note(
                "Critical path is split by basis: needs-graph runs use the workflow "
                "file's needs fetched at each run's head SHA; longest-job runs fell "
                "back (no parsed graph). Residual mixes both bases."
            )
        elif stats.critical_path_basis == "needs_graph":
            console.note(
                "Critical path uses the needs graph parsed from each run's workflow "
                "file at its head SHA."
            )
        else:
            console.note(
                "Critical path is the longest single job: no needs graph could be "
                "fetched or parsed for these runs (the jobs API returns no needs; "
                "reusable-workflow caller jobs also fall back)."
            )
    data: dict[str, object] = {
        "workflow": workflow,
        "limit": limit,
        "since": since.isoformat() if since else None,
        **stats.to_dict(),
    }
    return Outcome(Result.COMPLETED, EXIT_OK, data)


def add_parser(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    controller_runs = commands.add_parser(
        "runs",
        help="workflow runs in this repo since a time. With issue:N/pr:N, show that item's "
        "label-claim controller runs",
        description=(
            "With issue:N or pr:N: recent label-claim controller runs for that item, "
            "with their results. With no item: repository-wide workflow runs created "
            "since --since, newest first — status or conclusion, event, branch and "
            "head, and duration for finished runs. This is a list view only. "
            "'checks' says why a run's jobs failed."
        ),
    )
    controller_runs.add_argument(
        "what",
        nargs="?",
        default=None,
        help="issue:N or pr:N for label-claim controller runs. Omit for workflow runs",
    )
    controller_runs.add_argument(
        "--since",
        default="24h",
        help="workflow runs: how far back: 24h, 3d, 90m, or a date (default 24h)",
    )
    controller_runs.add_argument(
        "--status",
        choices=workflow_runs.STATUSES,
        help="workflow runs: only this status or conclusion, e.g. failure (default all)",
    )
    controller_runs.add_argument(
        "--workflow",
        metavar="FILE",
        help="workflow runs: only this workflow file or id, e.g. ci.yml (default all)",
    )
    controller_runs.add_argument(
        "--limit",
        type=int,
        default=None,
        help="runs to show (per-item 5, workflow runs 20, max 100)",
    )
    _common(controller_runs)

    stats = commands.add_parser(
        "ci-stats",
        help="CI timing statistics over recent successful runs (read-only)",
        description=(
            "Median and p90 wall time, queue to first job, critical-path execution, "
            "residual ready-gaps and runner-minutes. The sample uses the newest successful "
            "first-attempt runs of one workflow (50 by default, max 100). These numbers support "
            "the 10-minute CI target. --event/--branch narrow the sample before the command "
            "computes each figure. Use these filters to measure PR-head runs separately from "
            "push-to-main runs.\n\n"
            "A per-job breakdown ranks the longest jobs by median duration. Critical path uses "
            "jobs-API needs edges when present. The API returns none today, so it is the longest "
            "single job. Read-only: the command omits runs that lack jobs from decomposition. "
            "It counts those runs. It never fabricates them."
        ),
    )
    stats.add_argument(
        "--workflow",
        default="ci.yml",
        metavar="FILE",
        help="workflow file or id to measure (default ci.yml)",
    )
    stats.add_argument(
        "--limit",
        type=int,
        default=None,
        help="successful first-attempt runs to sample (default 50, max 100)",
    )
    stats.add_argument(
        "--since",
        default=None,
        help="only runs created since: 24h, 3d, 90m, or a date (default all sampled)",
    )
    stats.add_argument(
        "--event",
        action="append",
        default=None,
        metavar="NAME",
        help="only runs of this GitHub event, e.g. pull_request (repeatable, default all events)",
    )
    stats.add_argument(
        "--branch",
        action="append",
        default=None,
        metavar="NAME",
        help="only runs whose head branch is this, e.g. main (repeatable, default all branches)",
    )
    _common(stats)


COMMANDS = (
    Command("runs", cmd_runs),
    Command("ci-stats", cmd_ci_stats),
)
