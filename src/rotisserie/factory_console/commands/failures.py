from __future__ import annotations

import argparse
from datetime import UTC, datetime

from rotisserie.factory_console.commands._shared import (
    EXIT_OK,
    OUTCOME_WORDS,
    TARGET,
    Command,
    Outcome,
    _common,
    _split_target,
)
from rotisserie.factory_console.commands.status import parse_since
from rotisserie.factory_console.context import Context, UsageError
from rotisserie.factory_console.service import failures
from rotisserie.factory_console.tracker import WORKER_WORKFLOW, Result
from rotisserie.factory_console.ui import duration, local_time


def _when(stamp: str) -> str:
    try:
        return local_time(datetime.fromisoformat(stamp.replace("Z", "+00:00")))
    except ValueError:
        return stamp


def _class_word(name: str) -> str:
    return OUTCOME_WORDS.get(name, name.replace("_", " ")) if name else "unrecorded"


def _requested_target(what: str) -> failures.FailureTarget | None:
    if not what:
        return None
    if TARGET.match(what):
        kind, number = _split_target(what)
        return failures.FailureTarget(kind, number)
    if what.isdecimal() and int(what) > 0:
        return failures.FailureTarget("", int(what))
    raise UsageError(f"failures takes pr:N, issue:N or a bare item number, not {what!r}.")


def _target_label(target: failures.FailureTarget, found: list[failures.WorkerFailure]) -> str:
    if target.kind:
        return f"{target.kind}:{target.number}"
    kinds = sorted({row.target.split(":", 1)[0] for row in found if row.target})
    return f"{kinds[0]}:{target.number}" if len(kinds) == 1 else f"#{target.number}"


def cmd_failures(context: Context, arguments: argparse.Namespace) -> Outcome:
    if not 1 <= arguments.limit <= 300:
        raise UsageError("--limit must be between 1 and 300")
    console = context.console
    now = context.clock.now()
    start = parse_since(arguments.since, now)
    target = _requested_target(arguments.what)
    iso = start.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    window = failures.runs_window(context.github, WORKER_WORKFLOW, iso)
    found = failures.worker_failures(
        context.github,
        start,
        limit=arguments.limit,
        runs=window.runs,
        target=target,
    )
    groups = failures.group(found)
    label = _target_label(target, found) if target is not None else ""
    scope = f" for {label}" if label else ""
    console.heading(
        f"Failed worker runs{scope} since {local_time(start)} "
        f"({duration((now - start).total_seconds())} ago): {len(found)}"
    )
    if window.truncated:
        console.note(
            f"Sampled the newest {len(window.runs)} worker runs; older failures in this "
            "window are not listed."
        )
    if not found:
        if label:
            console.ok(f"No failed worker runs for {label} in this window")
        else:
            console.ok("No worker run failed in this window")
    for entry in groups:
        console.line()
        where = f"{entry.job} > {entry.step}" if entry.step else entry.job
        console.line(console.bold(f"{len(entry.runs)}×  {where}"))
        for error, count in entry.errors().most_common():
            console.line(f"  error {count}×  {error[:160]}")
        classes = ", ".join(
            f"{count} {_class_word(name)}" for name, count in entry.classes().most_common()
        )
        console.line(f"  recorded as: {classes}")
        if entry.causes() != entry.classes():
            causes = ", ".join(
                f"{count} {_class_word(name)}" for name, count in entry.causes().most_common()
            )
            console.line(f"  current rules count these as: {causes}")
        for run in entry.runs:
            provider = " / ".join(part for part in (run.provider, run.model) if part) or "?"
            details = "  ".join(
                part
                for part in (
                    _when(run.finished_at),
                    provider,
                    run.target or "no target",
                    run.outcome_class or "unrecorded",
                )
                if part
            )
            chosen = f"  chosen by {run.selection}" if run.selection else ""
            console.line(f"    {details}  {run.url}{chosen}")
    data: dict[str, object] = {
        "since": start.isoformat(),
        "count": len(found),
        "groups": [entry.to_dict() for entry in groups],
    }
    if target is not None:
        data["target"] = label
    if window.truncated:
        data["sampled_runs"] = len(window.runs)
        data["truncated"] = True
    return Outcome(Result.COMPLETED, EXIT_OK, data)


def add_parser(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    failed = commands.add_parser(
        "failures",
        help="failed worker runs grouped by job and step, with error, class and run links",
    )
    failed.add_argument(
        "what",
        nargs="?",
        help="only this item: pr:N, issue:N, or a bare N (matches either)",
    )
    failed.add_argument(
        "--since", default="10h", help="how far back: 10h, 2d, or a date (default 10h)"
    )
    failed.add_argument("--limit", type=int, default=60, help="newest failed runs to read (60)")
    _common(failed)


COMMANDS = (Command("failures", cmd_failures),)
CONTROLS = {
    "failures": ("read:failures",),
}
