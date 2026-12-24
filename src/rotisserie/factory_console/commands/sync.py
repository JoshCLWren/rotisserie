from __future__ import annotations

import argparse
import os
import re
from collections.abc import Sequence
from dataclasses import asdict

from rotisserie.factory_console.commands._shared import (
    EXIT_OK,
    Command,
    Outcome,
    _common,
    _split_target,
)
from rotisserie.factory_console.context import Context, UsageError
from rotisserie.factory_console.service import conflicts
from rotisserie.factory_console.service import sync as branch_sync
from rotisserie.factory_console.tracker import EXIT_CODES, Result


def cmd_conflicts(context: Context, arguments: argparse.Namespace) -> Outcome:
    kind, number = _split_target(arguments.what)
    if kind != "pr":
        raise UsageError("conflicts takes a pull request: pr:N")
    console = context.console
    report = conflicts.pr_conflicts(context.github, number)
    if not report.overlaps:
        console.ok(report.text)
    else:
        console.warn(report.text)
        for item in report.overlaps:
            gone = " (deleted on main)" if item.deleted else ""
            console.line(f"  {console.dot} {item.path}{gone}: {item.change or 'unknown change'}")
        console.line()
        if report.prs:
            console.line(
                "Both sides changed these files. If the merged change already did this PR's "
                "work, close it: baste close pr:"
                f"{number} --reason TEXT. Otherwise a person may need to merge by hand."
            )
    return Outcome(Result.COMPLETED, EXIT_OK, report.to_dict())


def _pr_numbers(values: Sequence[str], command: str) -> list[int]:
    numbers: list[int] = []
    for value in values:
        kind, number = _split_target(value)
        if kind != "pr":
            raise UsageError(f"{command} takes pull requests: pr:N")
        numbers.append(number)
    return numbers


def cmd_sync(context: Context, arguments: argparse.Namespace) -> Outcome:
    console = context.console
    numbers = _pr_numbers(arguments.what, "sync")
    if bool(numbers) == bool(arguments.all_stale):
        raise UsageError("Name pull requests (pr:N) or pass --all-stale, not both.")
    if arguments.max < 1:
        raise UsageError("--max must be 1 or more.")
    if arguments.contains and not re.fullmatch(r"[0-9a-f]{40}", arguments.contains):
        raise UsageError("--contains takes a full 40-character commit SHA.")
    rows = branch_sync.open_pull_rows(context.github)  # the one PR read this pass shares
    plan = (
        branch_sync.stale_plan(context.github, rows)
        if arguments.all_stale
        else branch_sync.explicit_plan(numbers, target=arguments.contains)
    )
    data: dict[str, object] = plan.to_dict()
    console.heading(f"Sync with main ({len(plan.candidates)})")
    for item in plan.candidates:
        console.line(f"  {console.dot} PR #{item.pr}: {item.why}")
    for held in plan.held:
        console.line(f"  {console.dot} {held.text}")
    for problem in plan.problems:
        console.warn(problem)
    if not plan.candidates:
        console.line("Nothing needs a sync.")
        return Outcome(Result.NO_WORK, EXIT_CODES[Result.NO_WORK], data)
    if arguments.dry_run:
        console.line("Dry run: nothing was changed.")
        return Outcome(Result.COMPLETED, EXIT_OK, data)
    if not arguments.yes:
        if not context.interactive:
            console.line("Nothing was changed. Add --yes to sync these pull requests.")
            return Outcome(Result.NO_WORK, EXIT_CODES[Result.NO_WORK], data)
        if not context.prompt.confirm(f"Sync {len(plan.candidates)} PR(s) with main?"):
            console.line("Nothing was changed.")
            return Outcome(Result.NO_WORK, EXIT_CODES[Result.NO_WORK], data)
    ledger, why = branch_sync.load_ledger()
    if ledger is None and not arguments.now:
        console.line(f"The factory store is not reachable from here: {why}.")
        console.line("Queueing instead: the scheduler syncs each one under a store lease.")
        queued = branch_sync.queue(context.github, plan, rows)
        for entry in queued:
            (console.ok if entry.ok else console.warn)(entry.text)
        data["queued"] = [asdict(entry) for entry in queued]
        data["neon"] = False
        result = Result.SUBMITTED if any(entry.ok for entry in queued) else Result.NO_WORK
        return Outcome(result, EXIT_CODES[result], data)
    holder = f"console-{os.environ.get('GITHUB_RUN_ID') or os.getpid()}"
    changes, note = branch_sync.execute(
        context.github, plan, rows, holder=holder, limit=arguments.max, now=arguments.now
    )
    if note:
        console.warn(
            f"The store was not consulted: {note}. Owner labels decided who holds each PR."
        )
    for change in changes:
        (console.ok if change.ok else console.warn)(change.text)
    data["synced"] = [change.to_dict() for change in changes]
    data["neon"] = not note
    if any(change.status == "error" for change in changes):
        return Outcome(Result.FAILED, EXIT_CODES[Result.FAILED], data)
    result = Result.SUBMITTED if any(change.ok for change in changes) else Result.NO_WORK
    return Outcome(result, EXIT_CODES[result], data)


def add_parser(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    syncer = commands.add_parser(
        "sync",
        help="merge main into factory PRs, only while no worker holds them",
        description=(
            "Merge the default branch into each pull request with GitHub's update-branch. "
            "Refuse if its head moved, so do not overwrite a worker's push. "
            "Refuse while a worker holds it. "
            "Store leases decide ownership if the repository uses the store. "
            "Otherwise use owner labels and report that the command did not consult the store. "
            "Report PRs with conflicts against main and leave them for merge-conflict work."
        ),
    )
    syncer.add_argument("what", nargs="*", help="pr:N (one or more)")
    syncer.add_argument(
        "--all-stale",
        action="store_true",
        help="every factory PR that is red only because main has since moved past the failure",
    )
    syncer.add_argument(
        "--contains", default="", metavar="SHA", help="done once the head contains this commit"
    )
    syncer.add_argument("--max", type=int, default=5, help="sync at most N PRs (default 5)")
    syncer.add_argument(
        "--now",
        action="store_true",
        help=(
            "without the store, sync immediately with owner labels, "
            "not the scheduler's leased sync. "
            "A worker can get a task during this operation."
        ),
    )
    syncer.add_argument("--dry-run", action="store_true", help="show the plan. Change nothing")
    syncer.add_argument(
        "--yes", "-y", action="store_true", help="sync without a confirmation prompt"
    )
    _common(syncer)

    clash = commands.add_parser(
        "conflicts", help="which of a pull request's files main also changed, and where"
    )
    clash.add_argument("what", help="pr:N")
    _common(clash)


COMMANDS = (
    Command("sync", cmd_sync),
    Command("conflicts", cmd_conflicts),
)
