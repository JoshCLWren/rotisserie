from __future__ import annotations

import argparse

from rotisserie.factory_console.commands._shared import EXIT_OK, Command, Outcome, _common
from rotisserie.factory_console.context import Context, UsageError
from rotisserie.factory_console.service import issue_parking
from rotisserie.factory_console.tracker import EXIT_CODES, Result


def add_parser(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = commands.add_parser(
        "park-plan", help="read-only issue park/unpark preview. Cannot modify factory state."
    )
    parser.add_argument("target", help="issue:N")
    parser.add_argument("--unpark", action="store_true")
    parser.add_argument("--reason", default="", help="reason for a prospective issue park")
    _common(parser)


def cmd_park_plan(context: Context, arguments: argparse.Namespace) -> Outcome:
    target = str(arguments.target)
    if not target.startswith("issue:"):
        raise UsageError("park-plan takes issue:N only, never a pull request.")
    ref = target.removeprefix("issue:")
    if not ref.isascii() or not ref.isdecimal() or int(ref) < 1:
        raise UsageError("Expected positive issue number.")
    reason = arguments.reason.strip()
    if not arguments.unpark and not reason:
        raise UsageError("A proposed park needs --reason.")
    report = issue_parking.preview(context.github, int(ref), unpark=arguments.unpark, reason=reason)
    console = context.console
    console.heading(f"Preview {report.operation} issue:{report.issue}")
    console.line("Current labels: " + ", ".join(report.current_labels))
    for blocker in report.blockers:
        console.warn(blocker)
    if report.proposed_labels is not None:
        console.line("Proposed labels: " + ", ".join(report.proposed_labels))
    console.note(
        "Read only; a fenced durable store transition is not implemented. Nothing changed."
    )
    if report.blockers:
        return Outcome(Result.NO_WORK, EXIT_CODES[Result.NO_WORK], report.to_dict())
    return Outcome(Result.COMPLETED, EXIT_OK, report.to_dict())


COMMANDS = (Command("park-plan", cmd_park_plan),)
CLI_ONLY = {
    "park-plan": (
        "preflight-only label and store snapshot for a future operator park command; "
        "no browser mutation or durable transition is implemented. The existing labels "
        "and leases controls show the live evidence in either control room."
    ),
}
