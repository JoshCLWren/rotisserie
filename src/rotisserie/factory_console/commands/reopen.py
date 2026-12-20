from __future__ import annotations

import argparse

from rotisserie.factory_console.commands._shared import (
    Command,
    EXIT_OK,
    Outcome,
    _common,
    _rows,
    _split_target,
)
from rotisserie.factory_console.commands.why import _bridge_failed
from rotisserie.factory_console.context import Context, UsageError
from rotisserie.factory_console.service import bridge, loops, reopen, review
from rotisserie.factory_console.tracker import EXIT_CODES, Result

REOPEN_HELP = """\
Reopen a pull request the factory closed, and stop the factory closing it again.

  baste reopen pr:5766
  baste reopen pr:5766 pr:5781 --yes

For each pull request it:

1. releases the loop park in the factory store and confirms the release, then
   writes the trusted park-release comment the console reads; the store release
   also re-ages the item, so only worker runs after the reopen count toward a
   new park instead of the closed attempt's runs;
2. replaces the labels atomically with factory, factory:review and
   factory:unowned, dropping stale stages and claim labels while keeping
   unrelated labels;
3. reopens the pull request last.

If the park release fails for any reason, it does not reopen: it names the
failed step and changes nothing. It refuses to touch a pull request that is
already open and not parked, that is claimed by a worker or outside agent, or
that is already merged. Outside a terminal nothing changes without --yes. When
this machine cannot reach the factory store, use --via github: the adopter's
trusted workflow has the store and runs the same command there.
"""

PARKS_HELP = """\
List the open pull requests the factory parked, with the head and the reason.

A park holds a pull request while its head stays the same. The console reads the
trusted self-heal park comments, which the dispatcher writes after the store
event, so this list is the factory's own view of what is benched and why. A PR
the sweep already closed is not listed; reopen it by number with `baste reopen
pr:N`.
"""
PARK_LIST_LIMIT = 100


def add_parser(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    reopen_parser = commands.add_parser(
        "reopen",
        help=REOPEN_HELP.splitlines()[0],
        description=REOPEN_HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    reopen_parser.add_argument("what", nargs="+", help="pr:N (one or more)")
    reopen_parser.add_argument("--yes", "-y", action="store_true", help="do not ask first")
    reopen_parser.add_argument(
        "--via",
        choices=("direct", "github"),
        default="direct",
        help="github runs the adopter's trusted workflow, which has the factory store",
    )
    _common(reopen_parser)
    parks = commands.add_parser(
        "parks",
        help=PARKS_HELP.splitlines()[0],
        description=PARKS_HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    _common(parks)


def _render(
    context: Context,
    reopened: list[dict[str, object]],
    refused: list[dict[str, object]],
) -> None:
    console = context.console
    for row in reopened:
        number = row.get("pr")
        head = str(row.get("head") or "")
        console.ok(f"Reopened PR #{number} at {head[:12] or 'unknown head'}")
        if row.get("park_released"):
            console.line(
                "      released the park in the factory store; reset attempts: only worker "
                "runs after now count toward a new park"
            )
        elif row.get("release_url"):
            console.line(
                "      wrote the trusted park release; the store had no park left to re-age"
            )
        labels = row.get("labels_after")
        if isinstance(labels, list) and labels:
            console.line(f"      labels: {', '.join(str(label) for label in labels)}")
        if row.get("release_url"):
            console.line(f"      release record: {row['release_url']}")
    for row in refused:
        if not row.get("reason"):
            continue
        if row.get("failed"):
            console.fail(str(row["reason"]))
        else:
            console.warn(str(row["reason"]))


def _confirm(context: Context, arguments: argparse.Namespace, count: int) -> Outcome | None:
    if arguments.yes:
        return None
    if not context.interactive:
        context.console.line("Nothing was changed. Add --yes to reopen these pull requests.")
        return Outcome(Result.NO_WORK, EXIT_CODES[Result.NO_WORK], {})
    if context.prompt.confirm(f"Reopen {count} pull request(s)?", default=False):
        return None
    context.console.line("Nothing was changed.")
    return Outcome(Result.NO_WORK, EXIT_CODES[Result.NO_WORK], {})


def cmd_reopen(context: Context, arguments: argparse.Namespace) -> Outcome:
    console = context.console
    numbers = []
    for what in arguments.what:
        kind, number = _split_target(what)
        if kind != "pr":
            raise UsageError("reopen takes pull requests: pr:N (issues are not parked)")
        numbers.append(number)
    if arguments.via == "github":
        stopped = _confirm(context, arguments, len(numbers))
        if stopped is not None:
            return stopped
        console.waiting("Reopening through the trusted factory workflow on GitHub")
        try:
            workflow = reopen.via_github(
                context.github, context.clock, numbers, started=context.progress
            )
        except bridge.BridgeError as exc:
            return _bridge_failed(context, exc, "The reopen workflow gave no result")
        console.finish()
        reopened_rows = _rows(workflow.get("reopened"))
        refused_rows = _rows(workflow.get("refused"))
        _render(context, reopened_rows, refused_rows)
        workflow["reopened"] = reopened_rows
        workflow["refused"] = refused_rows
        if any(row.get("failed") for row in refused_rows):
            result = Result.FAILED
        else:
            result = Result.COMPLETED if reopened_rows else Result.NO_WORK
        return Outcome(result, EXIT_CODES[result], workflow)
    now = context.clock.now()
    data: dict[str, object] = {"reopened": [], "refused": []}
    plans: list[reopen.Plan] = []
    refused: list[dict[str, object]] = []
    for number in numbers:
        try:
            found = reopen.plan(context.github, number, now=now)
        except reopen.Refused as exc:
            refused.append({"pr": number, "reason": str(exc)})
            continue
        except reopen.Failed as exc:
            refused.append({"pr": number, "reason": str(exc), "failed": True})
            continue
        plans.append(found)
        state = "closed" if found.state == "closed" else "open and parked"
        console.line(
            f"  {console.dot} PR #{found.pr} {found.title} ({state}); "
            "reopen, release the park, reset attempts, labels to factory/factory:review/"
            "factory:unowned"
        )
    data["refused"] = refused
    data["plans"] = [plan.to_dict() for plan in plans]
    _render(context, [], refused)
    if not plans:
        console.line("Nothing was reopened.")
        failed = any(row.get("failed") for row in refused)
        result = Result.FAILED if failed else Result.NO_WORK
        return Outcome(result, EXIT_CODES[result], data)
    stopped = _confirm(context, arguments, len(plans))
    if stopped is not None:
        stopped.data = data
        return stopped
    done: list[dict[str, object]] = []
    for item in plans:
        try:
            row = reopen.reopen(context.github, item.pr, now=now)
        except reopen.Refused as exc:
            refused.append({"pr": item.pr, "reason": str(exc)})
            continue
        except reopen.Failed as exc:
            refused.append({"pr": item.pr, "reason": str(exc), "failed": True})
            continue
        done.append(row.to_dict())
    _render(context, done, refused)
    data["reopened"] = done
    data["refused"] = refused
    if any(row.get("failed") for row in refused):
        result = Result.FAILED
    else:
        result = Result.COMPLETED if done else Result.NO_WORK
    return Outcome(result, EXIT_CODES[result], data)


def cmd_parks(context: Context, arguments: argparse.Namespace) -> Outcome:
    console = context.console
    now = context.clock.now()
    console.waiting("Reading the pull requests the factory parked")
    pulls = review.open_pulls(context.github)
    try:
        found = loops.parked(context.github, now=now, pulls=pulls, limit=PARK_LIST_LIMIT)
    except loops.IncompleteHistory as exc:
        console.finish()
        console.fail(f"Could not prove the factory park list, so it is not shown: {exc}")
        return Outcome(Result.FAILED, EXIT_CODES[Result.FAILED], {"parks": []})
    console.finish()
    console.heading(f"Self-heal parks ({len(found)})" if found else "Self-heal parks")
    if not found:
        console.line("No pull request is parked.")
    for row in found:
        head = str(row.get("head") or "")
        title = str(row.get("title") or "")
        console.line(f"  #{row['number']} {title}")
        console.line(
            f"      head {head[:12] or 'unknown'} · {row.get('text') or 'no reason recorded'}"
        )
    data: dict[str, object] = {"parks": found}
    return Outcome(Result.COMPLETED, EXIT_OK, data)


COMMANDS = (
    Command("reopen", cmd_reopen),
    Command("parks", cmd_parks),
)
