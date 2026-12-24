from __future__ import annotations

import argparse
from dataclasses import asdict

from rotisserie.factory_console import runtime
from rotisserie.factory_console.commands._shared import EXIT_OK, TARGET, Command, Outcome, _common
from rotisserie.factory_console.context import Context, UsageError
from rotisserie.factory_console.service import baseline, unstick, unstick_run
from rotisserie.factory_console.tracker import EXIT_CODES, Result
from rotisserie.factory_console.ui import Console


def cmd_unstick(context: Context, arguments: argparse.Namespace) -> Outcome:
    console = context.console
    if arguments.model and not arguments.provider:
        raise UsageError("Name the provider before the model.")
    if arguments.max_workers is not None and arguments.max_workers < 1:
        raise UsageError("--max must be 1 or more.")
    for item in [*arguments.skip, *arguments.only]:
        if not TARGET.match(item):
            raise UsageError(f"--skip/--only take pr:N or issue:N, not {item!r}.")
    found = unstick.plan(
        context.github,
        now=context.clock.now(),
        max_workers=arguments.max_workers,
        provider=arguments.provider,
        model=arguments.model,
        skip=frozenset(arguments.skip),
        only=frozenset(arguments.only),
        step=console.step,
    )
    console.finish()
    data: dict[str, object] = {"plan": found.to_dict()}
    _show_plan(console, found)
    if not found.assignments and not found.syncs:
        for problem in found.problems:
            console.fail(problem[0].upper() + problem[1:])
        return Outcome(Result.NO_WORK, EXIT_CODES[Result.NO_WORK], data)
    if arguments.dry_run:
        console.line("Dry run: nothing was started.")
        return Outcome(Result.COMPLETED, EXIT_OK, data)
    if not arguments.yes:
        if not context.interactive:
            console.line("Nothing was started. Add --yes to start these workers.")
            return Outcome(Result.NO_WORK, EXIT_CODES[Result.NO_WORK], data)
        count = len(found.assignments)
        work = [f"start {count} worker{'s' if count != 1 else ''}"] if count else []
        if found.syncs:
            work.append(f"sync {len(found.syncs)} PR(s) with main")
        if not context.prompt.confirm(" and ".join(work).capitalize() + "?"):
            console.line("Nothing was started.")
            return Outcome(Result.NO_WORK, EXIT_CODES[Result.NO_WORK], data)
    done = unstick_run.execute(context.github, context.clock, found, console.step)
    console.finish()
    for change in done.synced:
        (console.ok if change.ok else console.warn)(change.text)
    for item in done.started:
        if item.error:
            console.fail(f"{item.target}: not started", item.error)
        elif item.run_id is None:
            console.warn(f"{item.target}: sent, but its scheduler run could not be found")
        else:
            console.ok(f"{item.target}: request sent", item.url)
    if done.stopped:
        console.fail(f"Stopped before {len(done.not_attempted)} more actions", done.stopped)
    started = [
        {"target": item.target, "run_id": item.run_id, "url": item.url}
        for item in done.started
        if not item.error
    ]
    failed = [{"target": item.target, "error": item.error} for item in done.started if item.error]
    data.update(
        synced=[asdict(change) for change in done.synced],
        started=started,
        failed=failed,
        not_attempted=list(done.not_attempted),
    )
    if started:
        console.line()
        console.line("Watch them: baste status")
    if started or any(change.ok for change in done.synced):
        result = Result.SUBMITTED
    elif failed or done.stopped:
        result = Result.FAILED
        data["error"] = done.stopped or str(failed[0]["error"])
    else:
        result = Result.NO_WORK
    if done.stopped:
        data["stopped"] = done.stopped
    return Outcome(result, EXIT_CODES[result], data)


def _show_plan(console: Console, found: unstick.Plan) -> None:
    console.heading("What is holding the factory back")
    for reason in found.diagnosis:
        console.line(f"  {console.dot} {reason.text}")
    for reason in found.held:
        console.line(f"  {console.dot} {reason.text}")
    if found.obsolete:
        console.line()
        console.heading(f"Needs you: probably obsolete ({len(found.obsolete)})")
        for reason in found.obsolete:
            console.line(f"  {console.dot} {reason.text}")
        console.line(
            "  No worker is sent to these. Closing them frees their review-backlog slots: "
            "gh pr close N --comment REASON"
        )
    if found.needs_person:
        console.line()
        console.heading(f"Needs you: models keep failing ({len(found.needs_person)})")
        for reason in found.needs_person:
            console.line(f"  {console.dot} {reason.text}")
    if found.shared_failures:
        _show_shared_failures(console, found.shared_failures)
    for reason in found.waiting_on_main:
        console.line(f"  {console.dot} {reason.text}")
    if found.syncs:
        console.line()
        console.heading(f"Sync with main ({len(found.syncs)})")
        for pending in found.syncs:
            console.line(f"  {console.dot} PR #{pending.pr}: {pending.why}")
        console.line("  No worker: merging main into the branch is the repair.")
    if found.no_model:
        console.line()
        console.heading(f"Not started, and why ({len(found.no_model)})")
        for reason in found.no_model:
            console.line(f"  {console.dot} {reason.text}")
    if not found.assignments:
        return
    first = found.assignments[0]
    models = {(item.provider, item.model) for item in found.assignments}
    console.heading(f"Plan: {len(found.assignments)} workers")
    rows_meta = [("Why", first.why.split("; ", 1)[0])] if len(models) == 1 else []
    if len(models) == 1:
        rows_meta = [
            ("Provider", runtime.resolve_provider(first.provider).name),
            ("Model", first.model),
            *rows_meta,
        ]
    console.fields(
        [*rows_meta, ("Override", "On: targeted requests ignore the factory's own limits")]
    )
    rows = [
        [
            item.task.target.replace(":", " #").replace("pr", "PR"),
            unstick.ACTION_WORDS[item.task.action],
            item.model.split("/", 1)[-1],
            item.task.title if len(item.task.title) <= 50 else item.task.title[:49] + "…",
        ]
        for item in found.assignments
    ]
    console.table(["Item", "Work", "Model", "Title"], rows)
    for item in found.assignments:
        if any(word in item.why for word in ("missed", "authored", "picks the model")):
            console.line(f"  {item.task.target}: {item.why.split('; ', 1)[-1]}")
    for line in found.skipped_models:
        console.line(f"  Skipped {line}")
    if found.left_out:
        console.line(f"  {found.left_out} more could be started (raise --max)")
    console.line()


def _show_shared_failures(console: Console, incidents: tuple[baseline.Incident, ...]) -> None:
    console.line()
    console.heading(f"Failing because of main ({len(incidents)})")
    for incident in incidents:
        console.line(f"  {console.dot} {incident.text}")
        if incident.cause:
            console.line(f"      Likely cause: {incident.cause}")
        for line in incident.evidence:
            console.line(f"      - {line}")


def add_parser(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    clear = commands.add_parser(
        "unstick",
        help="start workers to clear the blocks on factory work",
        description=(
            "Read why work does not start. Plan the work to clear the block. "
            "For a full review backlog, review and repair those pull requests. "
            "Pick the provider and model with the best record of delivery. "
            "Start one worker per task after you confirm."
        ),
    )
    clear.add_argument("provider", nargs="?", help="use this provider instead of the best one")
    clear.add_argument("model", nargs="?", help="exact model (bare, or provider/model)")
    clear.add_argument("--max", type=int, dest="max_workers", help="start at most N workers")
    clear.add_argument(
        "--skip",
        action="append",
        default=[],
        metavar="ITEM",
        help="never start this item (pr:N or issue:N, repeatable)",
    )
    clear.add_argument(
        "--only",
        action="append",
        default=[],
        metavar="ITEM",
        help="start only these items (pr:N or issue:N, repeatable)",
    )
    clear.add_argument("--dry-run", action="store_true", help="show the plan. Start nothing")
    clear.add_argument(
        "--yes", "-y", action="store_true", help="start without a confirmation prompt"
    )
    _common(clear)


COMMANDS = (Command("unstick", cmd_unstick),)
