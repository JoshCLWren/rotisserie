from __future__ import annotations

import argparse
import os
import re
from typing import cast

from rotisserie.factory_console.commands._shared import EXIT_OK, Command, Outcome, _common, _via
from rotisserie.factory_console.commands.claims import cmd_label_doctor
from rotisserie.factory_console.context import Context, UsageError
from rotisserie.factory_console.github import obj
from rotisserie.factory_console.service import label_explain, label_glossary, label_projection
from rotisserie.factory_console.tracker import Result

HELP = """\
What each factory label means, for every label or for one issue or PR.

  baste labels                  Show the glossary of every factory label and state.
  baste labels 5963             Show each label on #5963 and what it means.
  baste labels --audit          Audit labels against the store (dry run).
  baste labels --repair         Apply the planned label changes.

The item form reads the item's labels from GitHub. A label with no glossary
entry is "not a factory label". The last line says what the labels show the
factory does next. Labels mirror the store, so 'baste why issue:N' gives the
full eligibility.
"""
ITEM = re.compile(r"^(?:(?:issue|pr):)?#?([1-9][0-9]*)$")


def add_parser(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    tags = commands.add_parser(
        "labels",
        help="show label meanings. Use --audit to report changes or --repair to apply them.",
        description=HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    tags.add_argument("item", nargs="?", help="issue or PR number (N, issue:N or pr:N)")
    tags.add_argument(
        "--audit", action="store_true", help="audit labels against the store (dry run)"
    )
    tags.add_argument("--repair", action="store_true", help="apply the planned label changes")
    tags.add_argument(
        "--projection",
        nargs="?",
        const="",
        choices=("", "off", "shadow", "enforce"),
        metavar="MODE",
        help="compare owner and stage labels with the store: off, shadow (report only) or "
        "enforce (write). Without MODE, use FACTORY_LABEL_PROJECTION. Default: off.",
    )
    tags.add_argument(
        "--backfill-stage",
        action="store_true",
        help="copy the stage labels of open items into the store, marked inferred",
    )
    tags.add_argument(
        "--delete-legacy",
        action="store_true",
        help="with --repair, also delete the obsolete label definitions it lists",
    )
    tags.add_argument(
        "--no-wait", action="store_true", help="with --via github, start the run and return"
    )
    tags.add_argument("--run", type=int, help="show the report of an earlier doctor run")
    _via(tags)
    _common(tags)


def _doctor(arguments: argparse.Namespace) -> bool:
    flags = (arguments.audit, arguments.repair, arguments.delete_legacy, arguments.no_wait)
    return any(flags) or bool(arguments.run) or arguments.via == "github"


def cmd_labels(context: Context, arguments: argparse.Namespace) -> Outcome:
    if arguments.projection is not None or arguments.backfill_stage:
        if _doctor(arguments) or (arguments.item and arguments.backfill_stage):
            raise UsageError("Use --projection and --backfill-stage on their own, locally")
        return _cmd_projection(context, arguments)
    if _doctor(arguments):
        if arguments.item:
            raise UsageError("Give an item number or a label doctor flag, not both")
        return cmd_label_doctor(context, arguments)
    if arguments.item is None:
        data = label_glossary.glossary()
        _show_glossary(context, data)
        return Outcome(Result.COMPLETED, EXIT_OK, data)
    found = ITEM.fullmatch(str(arguments.item).strip())
    if found is None:
        raise UsageError(f"Not an issue or PR number: {arguments.item}")
    data = label_explain.explain(context.github, int(found.group(1)))
    _show_item(context, data)
    return Outcome(Result.COMPLETED, EXIT_OK, data)


def _cmd_projection(context: Context, arguments: argparse.Namespace) -> Outcome:
    console = context.console
    try:
        mode = label_projection.mode_from(arguments.projection, os.environ)
        data: dict[str, object] = {}
        if arguments.backfill_stage:
            data["backfilled"] = label_projection.backfill(context.github)
            console.ok(
                f"Stage copied from labels for {len(cast(list[int], data['backfilled']))} items"
            )
            if arguments.projection is None:
                return Outcome(Result.COMPLETED, EXIT_OK, data)
        items = None
        if arguments.item:
            found = ITEM.fullmatch(str(arguments.item).strip())
            if found is None:
                raise UsageError(f"Not an issue or PR number: {arguments.item}")
            number = int(found.group(1))
            items = [obj(context.github.repo_api(f"issues/{number}"))]
        data |= label_projection.reconcile(context.github, mode, items)
    except (label_projection.StoreRefused, ValueError) as exc:
        console.fail(f"Label projection stopped: {exc}")
        return Outcome(Result.FAILED, 4, {"status": "unavailable", "reason": str(exc)})
    console.heading(f"Label projection ({mode})")
    if mode == "off":
        console.line("Off: nothing was read or written. Try --projection shadow.")
        return Outcome(Result.COMPLETED, EXIT_OK, data)
    for row in cast(list[dict[str, object]], data["drift"]):
        console.line(f"  {row['target']}: +{row['add']} -{row['remove']}")
    for row in cast(list[dict[str, object]], data["would_revoke"]):
        console.warn(f"  would revoke {row['target']} claim: {row['reason']}")
    for row in cast(list[dict[str, object]], data["skipped"]):
        console.warn(f"  skipped {row['target']}: {row['reason']}")
    drifted, applied = cast(list[object], data["drift"]), cast(list[object], data["applied"])
    console.ok(f"{len(drifted)} items differ from the store; {len(applied)} rewritten")
    return Outcome(Result.COMPLETED, EXIT_OK, data)


def _show_glossary(context: Context, data: dict[str, object]) -> None:
    console = context.console
    entries = data.get("entries")
    group = None
    for entry in entries if isinstance(entries, list) else []:
        if entry["group"] != group:
            group = entry["group"]
            console.heading(f"{str(group).capitalize()} labels")
        console.line(f"  {entry['name']}: {entry['meaning']}")
        console.line(f"      set by: {entry['set_by']}")
        console.line(f"      cleared by: {entry['cleared_by']}")
        console.line(f"      effect: {entry['effect']}")
    legacy = data.get("legacy")
    if isinstance(legacy, dict):
        console.heading("Legacy labels")
        console.line(f"  {legacy['meaning']} {legacy['cleared_by']}")
        console.line(f"  {', '.join(map(str, legacy.get('labels') or []))}")


def _show_item(context: Context, data: dict[str, object]) -> None:
    console = context.console
    console.heading(f"Labels on {data['target']} ({data['state']}): {data.get('title') or ''}")
    rows = data.get("labels")
    if not rows:
        console.line("  No labels.")
    for row in rows if isinstance(rows, list) else []:
        if row["factory"]:
            console.line(f"  {row['label']}: {row['meaning']} {row['effect']}")
        else:
            console.line(f"  {row['label']}: not a factory label")
    step = data.get("next")
    if step:
        console.line(f"Next: {step}")
    else:
        target = str(data["target"])
        hint = f"baste why {target}"
        if not target.startswith("issue:"):
            hint = f"baste follow {target} --once"
        console.line(f"Next: not clear from the labels; run {hint}")


COMMANDS = (Command("labels", cmd_labels),)
