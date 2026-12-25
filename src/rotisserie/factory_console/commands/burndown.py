from __future__ import annotations

import argparse
from datetime import datetime

from rotisserie.factory_console.commands._shared import EXIT_OK, Command, Outcome, _common
from rotisserie.factory_console.commands.status import parse_since
from rotisserie.factory_console.context import Context, UsageError
from rotisserie.factory_console.service import burndown
from rotisserie.factory_console.tracker import Result
from rotisserie.factory_console.ui import Console, duration

HELP = """\
Issue burn-down ETA: how long to close the open issues at the current pace.

  baste burndown                 use the last 7 days' pace
  baste burndown --since 24h     use another window
  baste burndown --json          one machine-readable document

Closures count only if the issue's via: label names a provider and model that are active now.
The provider is on and set up.
The model is not off through the fleet switch, excluded by the worker, paused or retired.
The report shows closures from inactive lanes and closures without a via: label.
It excludes them from the pace.

Issues opened in the window are new intake.
Net pace is active closures minus new intake per day, projected straight through to zero.
That is not a prediction of future intake or capacity.
The closure-only line shows the hypothetical time to zero if no new issues arrived.
When new issues outpace active closures, the net line says the backlog never reaches
zero at this pace.
Pull requests are not issues and do not count.
"""


def add_parser(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = commands.add_parser(
        "burndown",
        help=HELP.splitlines()[0],
        description=HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--since", default="7d", help="pace window: 7d, 24h, 30d or a date (default 7d)"
    )
    _common(parser)


def _since(value: str, now: datetime) -> datetime:
    try:
        found = parse_since(value, now)
    except UsageError:
        raise UsageError("--since takes 24h, 7d or another span like 12h or 3d") from None
    if found >= now:
        raise UsageError("--since must start before now")
    return found


def _when(moment: datetime | None) -> str:
    if moment is None:
        return "unknown"
    return moment.astimezone().strftime("%a %b %d %Y, %H:%M")


def _eta_text(days: float | None, eta: datetime | None, *, empty: bool) -> str:
    if empty:
        return "already zero"
    if days is None:
        return "unknown"
    text = duration(days * 86400)
    return f"{text} — around {_when(eta)}" if eta is not None else f"{text} (beyond 1,000 years)"


def render(console: Console, found: burndown.Burndown) -> None:
    console.heading(f"Issue burn-down at the last {found.window} pace (active lanes only)")
    closed = (
        f"{found.closed} total: {found.active_closures} active, "
        f"{found.inactive_closures} inactive, {found.unattributed_closures} no via:"
    )
    console.fields(
        [
            ("Open issues now", str(found.open_issues)),
            ("Closed in window", closed),
            (
                "Active closure pace",
                f"{found.active_closures} ({found.closures_per_day:.1f}/day)",
            ),
            (
                "Opened in window",
                f"{found.created} ({found.openings_per_day:.1f}/day)",
            ),
            (
                "Net burn",
                f"{found.net_change:+d} issues in {found.window} "
                f"({found.net_burn_per_day:+.1f}/day)",
            ),
        ]
    )
    console.line()
    if found.status == "empty":
        net_text = "already zero"
        closure_text = "already zero"
    elif found.status == "no_active_closures":
        net_text = "unknown: no closures from active lanes in the window"
        closure_text = "unknown: no closures from active lanes in the window"
    else:
        net_text = _eta_text(found.net_eta_days, found.net_eta, empty=found.open_issues == 0)
        if found.status == "growing":
            net_text = "never at this pace: new issues open faster than active lanes close them"
        elif found.status == "flat":
            net_text = "never at this pace: new issues open as fast as active lanes close them"
        closure_text = _eta_text(
            found.closure_only_eta_days,
            found.closure_only_eta,
            empty=found.open_issues == 0,
        )
    console.fields(
        [
            ("Time to zero", net_text),
            ("Without new intake", closure_text),
        ]
    )

    active = found.active_lanes
    if active:
        console.line()
        console.line(console.bold("Active lanes (closures in window)"))
        console.table(
            ["Provider", "Model", "Closures"],
            [[lane.route, lane.model, str(lane.closures)] for lane in active],
        )
    inactive = found.inactive_lanes
    if inactive:
        names = ", ".join(f"{lane.route}/{lane.model} ({lane.closures})" for lane in inactive[:6])
        more = f" and {len(inactive) - 6} more" if len(inactive) > 6 else ""
        console.line()
        console.note(f"Left out of pace, inactive lanes: {names}{more}")
    for note in found.notes:
        console.note(note)


def cmd_burndown(context: Context, arguments: argparse.Namespace) -> Outcome:
    console = context.console
    now = context.clock.now()
    since = _since(arguments.since, now)
    console.waiting("Reading open, closed and newly opened issues and active lanes")
    found = burndown.read(context.github, now=now, since=since, window=str(arguments.since))
    console.finish()
    render(console, found)
    return Outcome(Result.COMPLETED, EXIT_OK, found.to_dict())


COMMANDS = (Command("burndown", cmd_burndown),)
CONTROLS = {
    "burndown": ("read:burndown",),
}
