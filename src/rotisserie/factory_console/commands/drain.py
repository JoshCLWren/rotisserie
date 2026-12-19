from __future__ import annotations

import argparse

from rotisserie.factory_console.commands._shared import EXIT_OK, Outcome
from rotisserie.factory_console.commands.parser_insight import _common
from rotisserie.factory_console.context import Context, UsageError
from rotisserie.factory_console.service import drain, drain_arm
from rotisserie.factory_console.tracker import EXIT_CODES, Result
from rotisserie.factory_console.ui import Console, duration

READ_TIMEOUT = 30.0

HELP = """\
Arm every approved pull request for a safe unattended merge.

  baste drain                  show the plan; change nothing (the default)
  baste drain --execute        arm the armable pull requests
  baste drain --include-owned  also arm PRs a factory worker holds
  baste drain --max 5          evaluate only the 5 oldest open PRs
  baste drain --json           one JSON document

For every open pull request, oldest first, drain decides whether the current
head already carries what an unattended squash merge needs: a current-commit
outside approval (a comment or review naming this head, a Model: line
distinct from the head's authors, a final "Verdict: approve", and no standing
repair verdict at the same head), no merge conflict, no hold label, and a
head that contains the current base head. Checks split into: green or
waiting -> ARM; cancelled or no run ->
RERUN+ARM; failed -> SKIP with the failed check names.
Numeric factory:<digits>-owned PRs are skipped unless --include-owned.

--execute replaces the labels atomically with factory, factory:ready and
factory:unowned (keeping every other label), then runs
'gh pr merge --squash --match-head-commit HEAD --auto'. It never uses
--admin and never merges directly: GitHub waits for the checks. Each pull
request is bounded; one PR's error is reported and the others continue.
"""


def add_parser(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = commands.add_parser(
        "drain",
        help="arm every approved PR for auto-merge (dry run by default)",
        description=HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="show the plan (the default)")
    mode.add_argument("--execute", action="store_true", help="arm the armable pull requests")
    parser.add_argument(
        "--max",
        type=int,
        default=0,
        help="evaluate at most N pull requests, oldest first (default: every open PR)",
    )
    parser.add_argument(
        "--include-owned",
        action="store_true",
        help="also arm PRs a factory worker holds (factory:<digits> or factory:local)",
    )
    _common(parser)


def cmd_drain(context: Context, arguments: argparse.Namespace) -> Outcome:
    console = context.console
    github = context.github
    now = context.clock.now()
    execute_mode = bool(arguments.execute) and not arguments.dry_run
    if arguments.max < 0:
        raise UsageError("--max must be 0 or more.")
    saved = github.timeout
    github.timeout = min(saved, READ_TIMEOUT)
    try:
        console.waiting("Reading open pull requests and their approvals")
        found = drain.plan(
            github,
            now=now,
            include_owned=bool(arguments.include_owned),
            limit=arguments.max,
        )
    finally:
        github.timeout = saved
        console.finish()

    actions: tuple[drain.Action, ...] = ()
    if execute_mode and found.armable:
        console.waiting("Arming the approved pull requests")
        try:
            actions = drain_arm.execute(github, found)
        finally:
            console.finish()

    data = found.to_dict()
    data["mode"] = "execute" if execute_mode else "dry-run"
    data["actions"] = [action.to_dict() for action in actions]
    _show(console, found, actions, execute_mode=execute_mode)
    if not execute_mode:
        return Outcome(Result.COMPLETED, EXIT_OK, data)
    if not actions:
        if found.degraded:
            return Outcome(Result.FAILED, EXIT_CODES[Result.FAILED], data)
        return Outcome(Result.NO_WORK, EXIT_CODES[Result.NO_WORK], data)
    if any(not action.ok for action in actions):
        return Outcome(Result.FAILED, EXIT_CODES[Result.FAILED], data)
    return Outcome(Result.COMPLETED, EXIT_OK, data)


def _show(
    console: Console,
    found: drain.Plan,
    actions: tuple[drain.Action, ...],
    *,
    execute_mode: bool,
) -> None:
    counts = found.counts()
    console.heading(f"{'Drain' if execute_mode else 'Drain plan'} · {found.repo}")
    if found.candidates:
        console.table(
            ["PR", "Title", "Age", "Verdict", "Checks", "Head"],
            [
                [
                    f"#{row.pr}",
                    row.title[:44],
                    duration(row.age_hours * 3600),
                    row.display,
                    row.checks.bucket_text(),
                    row.head[:10] or "unknown",
                ]
                for row in found.candidates
            ],
        )
    else:
        console.line("No open pull request.")
    for note in found.degraded:
        console.warn(note)
    if found.truncated:
        console.warn("GitHub has more open pull requests than one page; this is a floor.")
    console.line()
    if not execute_mode:
        console.note(
            f"{counts['arm']} armable, {counts['rerun']} need a re-run first, "
            f"{counts['skip']} skipped. Nothing was changed: add --execute to arm them."
        )
        return
    for action in actions:
        (console.ok if action.ok else console.fail)(action.text)
        if action.rerun:
            console.line(f"    {action.rerun}")
    if not actions:
        console.note("Nothing to arm.")
        return
    armed = sum(1 for action in actions if action.ok)
    console.note(f"{armed} armed, {len(actions) - armed} failed.")
