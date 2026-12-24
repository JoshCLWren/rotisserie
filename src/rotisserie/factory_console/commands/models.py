from __future__ import annotations

import argparse
import json
from collections import Counter
from dataclasses import asdict
from pathlib import Path

from rotisserie.factory_console.commands._shared import (
    EXIT_OK,
    Command,
    Outcome,
    _common,
    _split_target,
)
from rotisserie.factory_console.commands.status import _stop_worker
from rotisserie.factory_console.context import Context, UsageError
from rotisserie.factory_console.service import close, groom
from rotisserie.factory_console.tracker import EXIT_CODES, Result
from rotisserie.factory_console.work import lookup


def cmd_groom(context: Context, arguments: argparse.Namespace) -> Outcome:
    if arguments.step == "inventory":
        return _groom_inventory(context, arguments)
    return _groom_apply(context, arguments)


def _groom_inventory(context: Context, arguments: argparse.Namespace) -> Outcome:
    console = context.console
    try:
        found = groom.inventory(context.github, timelines=not arguments.no_timelines)
    except groom.InventoryError as exc:
        console.fail(f"Could not read the whole backlog: {exc}")
        console.line("Nothing is reported, because a partial inventory would look complete.")
        return Outcome(Result.FAILED, EXIT_CODES[Result.FAILED], {"error": str(exc)})
    data = found.to_dict()
    if arguments.out:
        Path(arguments.out).write_text(json.dumps(data, indent=2) + "\n")
    console.heading(f"Open backlog: {len(found.issues)} issues, {len(found.prs)} pull requests")
    for kind, counts in found.counts.items():
        parts = ", ".join(f"{counts[key]} {key}" for key in groom.DISPOSITIONS if key in counts)
        console.line(f"  {'Issues' if kind == 'issue' else 'Pull requests'}: {parts}")
    shown = [
        item
        for item in (*found.prs, *found.issues)
        if arguments.all or item.signals or item.disposition != "active"
    ]
    if shown:
        console.line()
        rows = [
            [
                item.ref,
                item.disposition,
                item.owner.removeprefix("factory:"),
                "; ".join(signal.text for signal in item.signals)[:110],
            ]
            for item in shown
        ]
        console.table(["Item", "Disposition", "Held by", "Evidence"], rows)
    console.line()
    console.line("Review the evidence, write a plan, then: baste groom apply PLAN.json")
    if arguments.out:
        console.line(f"Full inventory: {arguments.out}")
    return Outcome(Result.COMPLETED, EXIT_OK, data)


def _groom_apply(context: Context, arguments: argparse.Namespace) -> Outcome:
    console = context.console
    try:
        actions = groom.parse_plan(Path(arguments.plan).read_text())
    except OSError as exc:
        raise UsageError(f"Cannot read the plan: {exc}") from None
    except groom.PlanError as exc:
        raise UsageError(f"The plan is not valid: {exc}") from None
    log = Path(arguments.log) if arguments.log else None

    def record(result: groom.Applied) -> None:
        if log is not None:
            entry = {**asdict(result), "repo": context.github.repo,
                     "at": context.clock.now().isoformat()}  # fmt: skip
            with log.open("a") as handle:
                handle.write(json.dumps(entry) + "\n")

    console.heading(
        f"{'Applying' if arguments.yes else 'Checking (dry run)'} {len(actions)} action(s)"
    )
    results = groom.apply(context.github, actions, write=arguments.yes, record=record)
    for result in results:
        line = f"{result.target} {result.op}: {result.text}"
        if result.status in ("applied", "would-apply"):
            console.ok(line)
        elif result.status == "skipped":
            console.line(f"  {console.dot} {line}")
        else:
            console.warn(f"{result.status}: {line}")
    tally = Counter(result.status for result in results)
    console.line()
    console.line(", ".join(f"{count} {status}" for status, count in sorted(tally.items())))
    if not arguments.yes and tally.get("would-apply"):
        console.line("Nothing was changed. Add --yes to apply.")
    data: dict[str, object] = {"results": [asdict(result) for result in results]}
    failed = tally.get("failed", 0)
    result_code = Result.FAILED if failed else Result.COMPLETED
    return Outcome(result_code, EXIT_CODES[result_code], data)


def cmd_close(context: Context, arguments: argparse.Namespace) -> Outcome:
    console = context.console
    numbers = []
    for what in arguments.what:
        kind, number = _split_target(what)
        if kind != "pr":
            raise UsageError("close takes pull requests: pr:N")
        numbers.append(number)
    plan = []
    for number in numbers:
        item = lookup(context.github, "pr", number)
        issue = None if arguments.keep_issue else close.linked_issue(context.github, number)
        plan.append((item, issue))
        held = f"; stop {item.provider or 'its worker'} first" if item.owner else ""
        also = f" and issue #{issue} (not planned)" if issue else ""
        console.line(f"  {console.dot} PR #{number}{also}{held}: {item.title}")
    console.line(f"  Comment: {arguments.reason}")
    if not arguments.yes:
        if not context.interactive:
            console.line("Nothing was closed. Add --yes to close these.")
            return Outcome(Result.NO_WORK, EXIT_CODES[Result.NO_WORK], {})
        if not context.prompt.confirm("Close these?", default=False):
            console.line("Nothing was closed.")
            return Outcome(Result.NO_WORK, EXIT_CODES[Result.NO_WORK], {})
    done = []
    for item, _ in plan:
        if item.owner and not _stop_worker(context, item, wait=True, purpose="close it"):
            console.fail(f"PR #{item.number} was left open: its worker did not stop")
            continue
        closed = close.close_pr(
            context.github, item.number, arguments.reason, with_issue=not arguments.keep_issue
        )
        with_issue = f" and issue #{closed.issue}" if closed.issue and closed.issue_was_open else ""
        console.ok(f"Closed PR #{item.number}{with_issue}")
        done.append(closed.to_dict())
    result = Result.COMPLETED if len(done) == len(plan) else Result.FAILED
    return Outcome(result, EXIT_CODES[result], {"closed": done})


def add_parser(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    shut = commands.add_parser(
        "close",
        help="close a pull request for unwanted work and the issue it delivers",
        description=(
            "Stop any worker that holds the pull request. Close the PR with your reason as the "
            "comment. Close the issue it delivers as 'not planned' so intake does not "
            "pick it up again."
        ),
    )
    shut.add_argument("what", nargs="+", help="pr:N (one or more)")
    shut.add_argument("--reason", required=True, help="reason to post as the close comment")
    shut.add_argument(
        "--keep-issue", action="store_true", help="close only the pull request, not its issue"
    )
    shut.add_argument("--yes", "-y", action="store_true", help="do not ask first")
    _common(shut)

    groom = commands.add_parser(
        "groom",
        help="inventory the whole open backlog, then apply reviewed corrections",
        description=(
            "inventory reads every open issue and PR with evidence for each. apply checks a "
            "reviewed JSON plan against live state and, with --yes, performs it."
        ),
    )
    groom_steps = groom.add_subparsers(dest="step", required=True)
    survey = groom_steps.add_parser("inventory", help="every open issue and PR, with evidence")
    survey.add_argument("--out", help="also write the full inventory (JSON) to this file")
    survey.add_argument(
        "--all", action="store_true", help="list every item, not only those with evidence"
    )
    survey.add_argument(
        "--no-timelines",
        action="store_true",
        help="skip per-issue merged-PR lookups (faster, less evidence)",
    )
    _common(survey)
    fix = groom_steps.add_parser("apply", help="check a reviewed plan. Use --yes to apply it")
    fix.add_argument("plan", help="JSON plan file (see docs/factory-console.md)")
    fix.add_argument("--yes", "-y", action="store_true", help="perform it (default: dry run)")
    fix.add_argument("--log", help="append each result (JSON lines) to this audit file")
    _common(fix)


COMMANDS = (
    Command("close", cmd_close),
    Command("groom", cmd_groom),
)
