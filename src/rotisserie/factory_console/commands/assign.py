from __future__ import annotations

import argparse
from pathlib import Path

from rotisserie.factory_console.commands._shared import EXIT_OK, Command, Outcome, _common
from rotisserie.factory_console.commands.pause import paused_refusal
from rotisserie.factory_console.context import Context, UsageError
from rotisserie.factory_console.service import assign, assign_task, claimops
from rotisserie.factory_console.tracker import EXIT_CODES, Result

MAX_TASK = 20000

ASSIGN_HELP = (
    "Claim the item for the agent: add its agent:NAME label, wait until the factory "
    "database accepts the claim, then post one task comment. Factory workers stay off "
    "it. Without --task the task follows the item's stage (review, merge-conflict, "
    "ci-repair, review-findings or implement) with conflicting files, failing checks "
    "and the linked issue's criteria. A merge-conflict task reads a few files per "
    "changed path. The agent ends it with 'baste finish', which removes agent:NAME "
    "and ends the claim."
)


def _task(arguments: argparse.Namespace) -> str:
    if arguments.task and arguments.task_file:
        raise UsageError("Give --task or --task-file, not both")
    if arguments.task_file:
        try:
            text = Path(arguments.task_file).read_text(encoding="utf-8")
        except OSError as exc:
            raise UsageError(f"Cannot read --task-file: {exc}") from None
    else:
        text = arguments.task or ""
    if len(text) > MAX_TASK:
        raise UsageError(f"The task is longer than {MAX_TASK} characters")
    return text


def cmd_assign(context: Context, arguments: argparse.Namespace) -> Outcome:
    claimops.parse_target(arguments.what)
    try:
        agent = assign.check_agent(arguments.agent)
    except ValueError as exc:
        raise UsageError(str(exc)) from None
    task = _task(arguments)
    refusal = paused_refusal(context, f"{arguments.what} was not assigned")
    if refusal is not None:
        return refusal
    console = context.console
    console.waiting(f"Claiming {arguments.what} for agent:{agent}")
    try:
        data = assign.assign(
            context.github,
            context.clock,
            arguments.what,
            agent,
            task=task,
            kind=arguments.kind or "",
            wait=not arguments.no_wait,
            timeout=float(arguments.timeout),
        )
    except assign_task.NoDefaultTask as exc:
        console.finish()
        raise UsageError(str(exc)) from None
    console.finish()
    if data["status"] not in ("assigned", "requested"):
        console.warn(f"{arguments.what}: not assigned; the claim was {data.get('reason')}")
        console.line("  No task was posted.")
        return Outcome(Result.NO_WORK, EXIT_CODES[Result.NO_WORK], data)
    claim = data.get("claim")
    claim_status = claim.get("status") if isinstance(claim, dict) else "requested"
    verb = "assigned to" if data["status"] == "assigned" else "requested for"
    console.ok(f"{arguments.what} {verb} agent:{agent}", f"{data['kind']} task")
    if data["status"] == "requested":
        console.line("  The factory answers in a comment on the item; the agent waits for it.")
    console.line(f"  Claim: {claim_status}")
    replaced = data.get("replaced")
    for old in replaced if isinstance(replaced, list) else []:
        console.line(f"  Removed {old}")
    if data.get("label_created"):
        console.line(f"  Created the label agent:{agent}")
    console.line(f"  Task comment ({data.get('comment')}): {data.get('comment_url')}")
    console.line(f"  The agent ends it with: baste finish {arguments.what}")
    return Outcome(Result.COMPLETED, EXIT_OK, data)


def cmd_assigned(context: Context, arguments: argparse.Namespace) -> Outcome:
    console = context.console
    rows = assign.assigned(context.github)
    now = context.clock.now()
    console.heading(f"Held by outside agents ({len(rows)})")
    if not rows:
        console.line("  No open item has an agent:* label.")
    else:
        console.table(
            ["Item", "Agent", "For", "Title"],
            [[row.target, row.agent, assign.held_for(row.since, now), row.title] for row in rows],
        )
    data: dict[str, object] = {
        "assigned": [{**row.to_dict(), "held_for": assign.held_for(row.since, now)} for row in rows]
    }
    return Outcome(Result.COMPLETED, EXIT_OK, data)


def add_parser(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    hand = commands.add_parser(
        "assign",
        help="hand an issue or PR to an outside agent: claim, agent:NAME label, task comment",
        description=ASSIGN_HELP,
    )
    hand.add_argument("what", help="issue:N or pr:N")
    hand.add_argument("--agent", required=True, help="agent name, e.g. claude (label agent:NAME)")
    hand.add_argument("--task", default="", help="the task text instead of the stage default")
    hand.add_argument("--task-file", default="", help="read the task text from this file")
    hand.add_argument(
        "--kind",
        choices=assign_task.KINDS,
        help="use this stage's default task instead of the item's current stage",
    )
    hand.add_argument("--no-wait", action="store_true", help="do not wait for the claim answer")
    hand.add_argument("--timeout", type=int, default=600, help="seconds to wait (600)")
    _common(hand)

    held = commands.add_parser(
        "assigned", help="items held by outside agents: who has each one and for how long"
    )
    _common(held)


COMMANDS = (
    Command("assign", cmd_assign),
    Command("assigned", cmd_assigned),
)
