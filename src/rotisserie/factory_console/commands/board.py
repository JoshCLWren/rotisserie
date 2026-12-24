from __future__ import annotations

import argparse
from typing import cast

from rotisserie.factory_console.commands._shared import EXIT_OK, Command, Outcome, _common
from rotisserie.factory_console.commands.why import _bridge_failed, _show_bridge, _snapshot
from rotisserie.factory_console.context import Context, UsageError
from rotisserie.factory_console.github import Obj, items, obj
from rotisserie.factory_console.service import board as board_service
from rotisserie.factory_console.service import board_publish, bridge
from rotisserie.factory_console.tracker import EXIT_CODES, Result

HELP = """\
The factory board: baste ready plus live pull request, ownership and deploy facts.

  baste board                  show it; nothing is written
  baste board --print          print the Markdown that would be published
  baste board --refresh        publish it to the board discussion
  baste board --json           one JSON document

A row is executable only when `baste ready` offers it, the factory store was
read and its ownership is not contradictory; every other row says why not.
--refresh publishes only a board whose store view was read (use --via github
when this machine cannot read the store) and never replaces a newer one. The
discussion is --discussion N, or the FACTORY_BOARD_DISCUSSION repository variable.
"""


def add_parser(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = commands.add_parser(
        "board",
        help=HELP.splitlines()[0],
        description=HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--refresh", action="store_true", help="publish to the board discussion")
    mode.add_argument("--print", dest="markdown", action="store_true", help="print the Markdown")
    parser.add_argument("--discussion", type=int, help="board discussion number")
    parser.add_argument(
        "--via",
        choices=("direct", "github"),
        default="direct",
        help="github reads the work list through the repository's read-only workflow",
    )
    _common(parser)


def cmd_board(context: Context, arguments: argparse.Namespace) -> Outcome:
    number = 0
    if arguments.refresh:
        try:
            number = board_publish.discussion_number(context.github, arguments.discussion)
        except ValueError as exc:
            raise UsageError(str(exc)) from None
    try:
        snapshot = _snapshot(context, arguments.via)
    except bridge.BridgeError as exc:
        return _bridge_failed(context, exc, "The board could not be read")
    data = board_service.read(context.github, snapshot)
    payload = cast(dict[str, object], data)
    console = context.console
    if arguments.markdown:
        try:
            console.line(board_publish.render_markdown(data))
        except ValueError as exc:
            console.fail(str(exc))
            return Outcome(Result.FAILED, EXIT_CODES[Result.FAILED], payload)
    else:
        _show(context, data)
    _show_bridge(console, snapshot)
    if not arguments.refresh:
        return Outcome(Result.COMPLETED, EXIT_OK, payload)
    try:
        published = board_publish.publish(context.github, number, data)
    except ValueError as exc:
        console.fail(str(exc))
        payload["publication"] = {"published": False, "reason": str(exc)}
        return Outcome(Result.FAILED, EXIT_CODES[Result.FAILED], payload)
    payload["publication"] = published
    if published["published"]:
        console.ok("Board published", str(published["url"]))
    else:
        console.warn(f"Not published: {published['reason']}")
    return Outcome(Result.COMPLETED, EXIT_OK, payload)


def _show(context: Context, data: Obj) -> None:
    console = context.console
    metrics = obj(data["metrics"])
    console.heading(f"Factory board at {data['snapshot_at']}")
    console.line(f"Deploy: {data['deploy']}")
    console.line(" · ".join(f"{name.replace('_', ' ')} {value}" for name, value in metrics.items()))
    if not obj(data["baste"])["ok"]:
        console.warn(f"Factory store not read: {obj(data['baste'])['note']}. Try --via github.")
    rows = [
        [
            str(row["rank"]),
            str(row["target"]),
            "yes" if row["executable"] else "no",
            str(row["owner"] or "-"),
            str(row["next_action"])[:80],
        ]
        for row in items(data["queue"])
    ]
    if rows:
        console.table(["#", "Item", "Executable", "Owner", "Next action"], rows)


COMMANDS = (Command("board", cmd_board),)
CONTROLS = {
    "board": ("read:board",),
}
