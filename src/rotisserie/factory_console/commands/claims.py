from __future__ import annotations

import argparse
import json
import os
import re
from pathlib import Path

from rotisserie.factory_console.commands._shared import EXIT_OK, Outcome, _rows
from rotisserie.factory_console.commands.status import parse_since
from rotisserie.factory_console.commands.why import _bridge_failed, _show_bridge
from rotisserie.factory_console.context import Context, UsageError
from rotisserie.factory_console.github import GitHubError
from rotisserie.factory_console.service import (
    assign,
    bridge,
    ci_job_stats,
    ci_stats,
    claimops,
    labelclaims,
    labels,
    workflow_runs,
)
from rotisserie.factory_console.tracker import EXIT_CODES, Result
from rotisserie.factory_console.ui import Console, duration, local_time


def _show_claim_answer(console: Console, data: dict[str, object]) -> Outcome:
    status = str(data.get("status") or "unknown")
    comment = str(data.get("status_comment") or "")
    run = data.get("run")
    if status in ("reserved", "released", "already-held"):
        console.ok(f"{data.get('target')}: {status}")
    elif status in ("requested",):
        console.ok(f"{data.get('target')}: label changed; the controller answers on the item")
    else:
        console.warn(f"{data.get('target')}: {status} ({data.get('reason', 'no reason given')})")
    for line in comment.splitlines():
        if line.strip() and not line.startswith("**"):
            console.line(f"  {line.strip()}")
    if isinstance(run, dict):
        console.line(f"  Controller run: {run.get('url')}")
    if data.get("follow"):
        console.line(f"  Follow: {data['follow']}")
    good = status in ("reserved", "released", "already-held", "requested")
    result = (
        Result.COMPLETED if good else Result.NO_WORK if status == "conflict" else Result.UNKNOWN
    )
    return Outcome(result, EXIT_OK if good else EXIT_CODES[result], data)


def cmd_claim(context: Context, arguments: argparse.Namespace) -> Outcome:
    claimops.parse_target(arguments.what)
    context.console.waiting(f"Requesting {arguments.what} and waiting for the controller")
    data = claimops.claim(
        context.github,
        context.clock,
        arguments.what,
        wait=not arguments.no_wait,
        timeout=float(arguments.timeout),
    )
    context.console.finish()
    return _show_claim_answer(context.console, data)


def cmd_finish(context: Context, arguments: argparse.Namespace) -> Outcome:
    _, number = claimops.parse_target(arguments.what)
    context.console.waiting(f"Finishing {arguments.what} and waiting for the hand-off")
    data = claimops.finish(
        context.github,
        context.clock,
        arguments.what,
        wait=not arguments.no_wait,
        timeout=float(arguments.timeout),
    )
    context.console.finish()
    if data.get("store") == "unknown" or data.get("status") == "held":
        # Unknown ownership holds: never drop the agent:* projection on a guess.
        removed: list[str] = []
        context.console.warn("Claim state is unknown; the agent:* hold was left in place.")
    else:
        try:
            removed = assign.remove_agent_labels(context.github, number)
        except GitHubError as exc:
            removed = []
            data["agent_labels_error"] = str(exc)
            context.console.warn(f"Could not remove the agent:* labels: {exc}")
    data["agent_labels_removed"] = removed
    for name in removed:
        context.console.line(f"  Removed {name}")
    return _show_claim_answer(context.console, data)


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


def _describe_view(view: dict[str, object]) -> str:
    parts = [str(view.get("state"))]
    for key in ("stage", "owner", "checks"):
        if view.get(key):
            parts.append(f"{key} {view[key]}")
    if view.get("merged"):
        parts.append("merged")
    claims = view.get("claim_labels")
    if claims:
        parts.append(", ".join(map(str, _rows_or_list(claims))))
    issue = view.get("issue")
    if isinstance(issue, dict):
        parts.append(
            f"{issue.get('target')} {issue.get('state')} {issue.get('stage') or ''}".strip()
        )
    return "; ".join(parts)


def cmd_follow(context: Context, arguments: argparse.Namespace) -> Outcome:
    claimops.parse_target(arguments.what)
    console = context.console
    if arguments.once:
        view = claimops.snapshot(context.github, arguments.what)
        console.line(f"{arguments.what}: {_describe_view(view)}")
        return Outcome(Result.COMPLETED, EXIT_OK, view)
    if arguments.interval < 15 or arguments.timeout < 0:
        raise UsageError("--interval must be at least 15 seconds and --timeout 0 or more")

    def changed(view: dict[str, object], keys: list[str]) -> None:
        stamp = context.clock.now().astimezone().strftime("%I:%M:%S %p")
        console.line(f"{stamp} {arguments.what}: {_describe_view(view)}")

    data = claimops.follow(
        context.github,
        context.clock,
        arguments.what,
        interval=float(arguments.interval),
        timeout=float(arguments.timeout),
        on_change=changed,
    )
    if data["status"] == "finished":
        console.ok(f"Done following {arguments.what}: {data.get('reason')}")
        return Outcome(Result.COMPLETED, EXIT_OK, data)
    console.warn(f"Stopped following {arguments.what} after {arguments.timeout}s")
    return Outcome(Result.NO_WORK, EXIT_CODES[Result.NO_WORK], data)


def cmd_label_doctor(context: Context, arguments: argparse.Namespace) -> Outcome:
    console = context.console
    if arguments.delete_legacy and not arguments.repair:
        console.fail("--delete-legacy needs --repair")
        return Outcome(Result.FAILED, 2, {})
    mode = (
        "delete-legacy" if arguments.delete_legacy else "repair" if arguments.repair else "dry-run"
    )
    if arguments.run:
        data = claimops.run_report(context.github, arguments.run)
        _show_label_report(console, data)
        return Outcome(Result.COMPLETED, EXIT_OK, data)
    if arguments.via == "github":
        if not arguments.no_wait:
            console.waiting("Running the label doctor workflow on GitHub")
        try:
            data = claimops.doctor(
                context.github,
                context.clock,
                mode,
                wait=not arguments.no_wait,
                started=context.progress,
            )
        except bridge.BridgeError as exc:
            return _bridge_failed(context, exc, "The label doctor did not report")
        console.finish()
        if arguments.no_wait:
            _show_bridge(console, data)
            return Outcome(Result.SUBMITTED, EXIT_OK, data)
    else:
        if arguments.no_wait:
            raise UsageError("--no-wait needs --via github")
        try:
            if arguments.repair:
                report = labels.repair(
                    context.github, delete_legacy=arguments.delete_legacy, now=context.clock.now()
                )
            else:
                report, _ = labels.audit(context.github, now=context.clock.now())
        except (RuntimeError, ValueError) as exc:
            console.fail(f"Label doctor could not run: {exc}")
            return Outcome(Result.FAILED, 4, {"reason": str(exc)})
        data = report.to_dict()
    _show_label_report(console, data)
    if not data.get("changes") and not data.get("applied"):
        console.ok("No label changes needed.")
    elif mode == "dry-run":
        suffix = " --via github" if arguments.via == "github" else ""
        console.line(f"Apply these changes: baste labels --repair{suffix}")
    return Outcome(Result.COMPLETED, EXIT_OK, data)


def _show_label_report(console: Console, data: dict[str, object]) -> None:
    console.heading(f"Label doctor ({data.get('mode', '?')})")
    console.line(f"Authority: {data.get('authority', '?')}")
    shown = _rows(data.get("applied")) or _rows(data.get("changes"))
    for change in shown:
        reasons = "; ".join(str(reason) for reason in _rows_or_list(change.get("reasons")))
        console.line(
            f"  {change.get('target')}: +{change.get('add')} -{change.get('remove')} ({reasons})"
        )
    for hold in _rows(data.get("holds")):
        held = "; ".join(map(str, _rows_or_list(hold.get("holds"))))
        console.warn(f"  {hold.get('target')}: held ({held})")
    legacy = _rows_or_list(data.get("deleted_definitions")) or _rows_or_list(
        data.get("legacy_definitions")
    )
    if legacy:
        verb = "Deleted" if data.get("deleted_definitions") else "Obsolete definitions"
        console.line(f"{verb}: {', '.join(map(str, legacy))}")
    for skip in _rows(data.get("skipped")):
        console.warn(f"  skipped {skip.get('target')}: {skip.get('reason')}")
    _show_bridge(console, data)


def _rows_or_list(value: object) -> list[object]:
    return list(value) if isinstance(value, (list, tuple)) else []


def cmd_label_event(context: Context, arguments: argparse.Namespace) -> Outcome:
    environment = dict(os.environ)
    if environment.get("GITHUB_ACTIONS") != "true":
        context.console.fail("label-event runs only in trusted Actions")
        return Outcome(Result.FAILED, 4, {"status": "refused"})
    payload = json.loads(Path(arguments.event_path).read_text())
    result = labelclaims.handle(
        context.github, environment.get("GITHUB_EVENT_NAME", ""), payload, environment
    )
    if result.get("status") != "ignored":
        try:
            _, number = labelclaims._target(payload)
            result["doctor"] = labelclaims.doctor_after(context.github, number)
        except Exception as exc:  # noqa: BLE001 - the periodic doctor repairs later
            result["doctor"] = {"status": "skipped", "reason": type(exc).__name__}
    context.console.line(json.dumps(result, default=str))
    return Outcome(Result.COMPLETED, EXIT_OK, result)
