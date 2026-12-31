from __future__ import annotations

import argparse

from rotisserie.factory_console.commands import lease_preflight
from rotisserie.factory_console.commands._shared import (
    EXIT_OK,
    Command,
    Outcome,
    _common,
    _rows,
    _split_target,
    _via,
)
from rotisserie.factory_console.commands.why import _bridge_failed, _show_bridge
from rotisserie.factory_console.context import Context
from rotisserie.factory_console.service import bridge, claimops
from rotisserie.factory_console.service import sync as branch_sync
from rotisserie.factory_console.tracker import EXIT_CODES, Result
from rotisserie.factory_console.ui import Console


def cmd_leases(context: Context, arguments: argparse.Namespace) -> Outcome:
    if getattr(arguments, "verdict", False):
        return lease_preflight.command(context, arguments)
    console = context.console
    numbers = [_split_target(value)[1] for value in arguments.what]
    if arguments.release_expired:
        purged, why = branch_sync.release_expired(context.github)
        if purged is None:
            console.fail(f"Cannot release leases: {why}.")
            return Outcome(Result.NO_WORK, EXIT_CODES[Result.NO_WORK], {"note": why})
        console.ok(f"Removed {purged} lease row(s) that expired over an hour ago.")
        return Outcome(Result.COMPLETED, EXIT_OK, {"released": purged})
    if arguments.via == "github":
        console.waiting("Reading store leases through the read-only operator workflow on GitHub")
        try:
            data = claimops.leases(
                context.github, context.clock, list(arguments.what), started=context.progress
            )
        except bridge.BridgeError as exc:
            return _bridge_failed(context, exc, "The leases could not be read")
        console.finish()
    else:
        data = branch_sync.lease_report(context.github, numbers=numbers, owners=True).to_dict()
    _show_leases(console, data)
    return Outcome(Result.COMPLETED, EXIT_OK, data)


def _show_leases(console: Console, data: dict[str, object]) -> None:
    if data.get("note"):
        console.warn(f"{data['note']}. Showing owner labels instead.")
    console.heading(f"Leases ({'store' if data.get('source') == 'neon' else 'owner labels'})")
    rows = _rows(data.get("rows"))
    if not rows:
        console.line("Nothing is held.")
    else:
        console.table(
            ["Item", "Held by", "State", "Expires", "Owning run"],
            [
                [
                    str(row.get("target")),
                    str(row.get("holder")),
                    "active" if row.get("active") else "expired",
                    str(row.get("expires_at")),
                    str(row.get("owner_run") or "-"),
                ]
                for row in rows
            ],
        )
    _show_bridge(console, data)


def add_parser(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    holds = commands.add_parser(
        "leases",
        help="who holds which factory item (store leases, or owner labels without the store)",
    )
    holds.add_argument("what", nargs="*", help="pr:N or issue:N (default: every lease)")
    holds.add_argument(
        "--release-expired",
        action="store_true",
        help="delete lease rows that expired over an hour ago (never an active claim)",
    )
    holds.add_argument(
        "--verdict",
        action="store_true",
        help=(
            "print one explicit LEASE_VERDICT line (clear, held-by-<holder>, or "
            "unavailable-with-evidence-<reason>) instead of the lease table. "
            "Empty owner labels are never proof of no lease"
        ),
    )
    _via(holds)
    _common(holds)


COMMANDS = (Command("leases", cmd_leases),)
