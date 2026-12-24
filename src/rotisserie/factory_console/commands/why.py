from __future__ import annotations

import argparse
from collections.abc import Sequence

from rotisserie.factory_console.commands._shared import (
    EXIT_OK,
    Command,
    Outcome,
    _common,
    _rows,
    _split_target,
    _via,
)
from rotisserie.factory_console.commands.settings import _variables
from rotisserie.factory_console.context import Context, UsageError
from rotisserie.factory_console.service import (
    bridge,
    claimops,
    declarations,
    frontier,
    pr_why,
    queue,
)
from rotisserie.factory_console.service import ready as ready_service
from rotisserie.factory_console.service.category_words import CATEGORY_WORDS
from rotisserie.factory_console.tracker import EXIT_CODES, Result
from rotisserie.factory_console.ui import Console


def cmd_why(context: Context, arguments: argparse.Namespace) -> Outcome:
    number: int | None = None
    if arguments.what:
        if arguments.what.isdecimal():
            number = int(arguments.what)
            if pr_why.is_pull_request(context.github, number):
                return _why_pr(context, number)
        else:
            kind, number = _split_target(arguments.what)
            if kind == "pr":
                return _why_pr(context, number)
            if kind != "issue":
                raise UsageError("'why' takes issue:N or pr:N.")
    now = int(context.clock.now().timestamp())
    variables = _variables(context.github)
    if number is None:
        summary = frontier.why_queue(context.github, now=context.clock.now(), variables=variables)
        _show_queue(context.console, summary)
        found = ready_service.dependencies(context.github.repo, summary.board.issues)
        _show_cycles(context.console, found)
        return Outcome(Result.COMPLETED, EXIT_OK, {**summary.to_dict(), "dependencies": found})
    board = queue.read_board(context.github, dict(variables), now)
    answer = frontier.why_issue(
        context.github, number, now=context.clock.now(), variables=variables, board=board
    )
    links = ready_service.dependencies(context.github.repo, board.issues, number)
    open_numbers = {
        candidate
        for row in board.issues
        if isinstance((candidate := row.get("number")), int)
        and str(row.get("state") or "OPEN").upper() == "OPEN"
    }
    body = next(
        (str(row.get("body") or "") for row in board.issues if row.get("number") == number), ""
    )
    refs = declarations.declared(context.github.repo, body, number)
    states = declarations.read_states(context.github, refs, open_numbers, {})
    declared = {ref.display(context.github.repo): state for ref, state in states.items()}
    links["declared"] = declared
    unresolved = [key for key, state in declared.items() if state != "closed"]
    _show_answer(context, answer)
    if unresolved and answer.verdict.status == "ready":
        context.console.warn(
            "Dispatcher reports ready; open or unverified declarations: " + ", ".join(unresolved)
        )
    if board.claims.problem:
        context.console.warn(f"Store claims were not checked: {board.claims.problem}")
    for name, state in declared.items():
        context.console.line(f"  Declared dependency {name}: {state}")
    _show_links(context.console, number, links, open_numbers)
    data = answer.to_dict()
    data["ref"] = f"issue:{number}"
    reasons = [reason.text for reason in answer.verdict.reasons]
    if links["reason"] and answer.verdict.status == "ready":
        data["status"] = "held"
        reasons.append(str(links["reason"]))
    data["reasons"] = reasons
    data["dependencies"] = links
    if arguments.via == "github":
        context.console.waiting("Reading who holds it through the label claim workflow")
        try:
            held = claimops.leases(
                context.github, context.clock, [f"issue:{number}"], started=context.progress
            )
        except bridge.BridgeError as exc:
            context.console.finish()
            context.console.warn(f"Could not read store holders: {exc}")
        else:
            context.console.finish()
            rows = _rows(held.get("rows"))
            data["holders"] = rows
            for row in rows:
                context.console.line(f"  Held by {row.get('holder')} ({row.get('expires_at')})")
            if not rows:
                context.console.line("  No store lease holds it.")
    return Outcome(Result.COMPLETED, EXIT_OK, data)


def _why_pr(context: Context, number: int) -> Outcome:
    """What stands between a pull request and a merge, at its exact head."""
    answer = pr_why.explain_pr(context.github, number)
    console = context.console
    console.heading(f"PR #{number}  {answer.title}" if answer.title else f"PR #{number}")
    if answer.status in ("merged", "closed"):
        console.line(f"It is {answer.status}; nothing more to do.")
    else:
        if answer.status == "mergeable":
            console.ok("Ready to merge", "approved at this head and every check passes")
        elif answer.status == "waiting":
            console.warn("Waiting: it merges once the running checks pass")
        else:
            console.fail("Not mergeable yet")
        console.line(
            f"  Head {answer.head[:9]} on {answer.base}; checks: "
            f"{answer.checks.get('passed', 0)} passed, {answer.checks.get('failing', 0)} failing, "
            f"{answer.checks.get('pending', 0)} running"
        )
        approval = answer.approval
        if approval.get("approved") is True:
            console.line(f"  Approved at this head by {approval.get('model')}")
        for reason in answer.reasons:
            console.line(f"  {console.dot} {reason.text}")
        if answer.next:
            console.line(f"  Labels say: {answer.next}")
    console.link("Pull request", answer.url or context.url(f"/pull/{number}"))
    return Outcome(Result.COMPLETED, EXIT_OK, answer.to_dict())


def _show_links(
    console: Console,
    number: int,
    found: dict[str, object],
    open_numbers: set[int],
) -> None:
    links = found.get("links")
    closed_gate = False
    for link in links if isinstance(links, list) else []:
        src, dst, kind = link["src"], link["dst"], link["kind"]
        origin = "issue body" if link["origin"] == "body" else "factory"
        other = src if dst == number else dst
        live = other in open_numbers
        declared = found.get("declared")
        if dst == number and kind == "blocks" and isinstance(declared, dict):
            if declared.get(f"#{other}") == "unknown":
                continue  # already reported; absence from the open board is not proof of closure
        if kind == "blocks":
            if dst == number:
                words = (
                    f"Blocked by #{other}"
                    if live
                    else f"Closed blocker #{other} (no longer blocking)"
                )
            else:
                words = f"Blocks #{other}" if live else f"Blocked #{other}, now closed"
            closed_gate = closed_gate or not live
        elif kind == "parent-child":
            words = f"Child of #{other}" if dst == number else f"Parent of #{other}"
            if not live:
                words += " (closed)"
                closed_gate = True
        else:
            words = f"{kind} #{other}" if live else f"{kind} #{other} (closed)"
        console.line(f"  {words} ({kind}, from the {origin})")
    if closed_gate:
        console.note("A closed blocker does not hold this issue; check the verdict above.")
    if found.get("reason"):
        console.fail(f"Dependencies hold it: {found['reason']}")
    _show_cycles(console, found)


def _show_cycles(console: Console, found: dict[str, object]) -> None:
    cycles = found.get("cycles")
    for cycle in cycles if isinstance(cycles, list) else []:
        loop = " -> ".join(f"#{n}" for n in [*cycle, cycle[0]])
        console.warn(f"Dependency cycle: {loop}. Remove one link to release it.")
    notes = found.get("notes")
    if console.verbose:
        for note in notes if isinstance(notes, list) else []:
            console.line(f"  {note}")


def _show_answer(context: Context, answer: queue.IssueAnswer) -> None:
    console = context.console
    number, found = answer.issue, answer.verdict
    console.heading(f"#{number}  {answer.title}" if answer.title else f"#{number}")
    if found.status == "ready":
        console.ok("Eligible now", "the next free worker can pick it up")
        console.line(
            "  Order among eligible work follows the priority settings; "
            f"to move it up: baste prioritize issue:{number}"
        )
    elif found.status == "waiting":
        console.warn("Eligible, but held back by the factory's limits")
    else:
        console.fail("Not picked up automatically")
    for reason in found.reasons:
        console.line(f"  {console.dot} {reason.text}")
    if found.status != "ready":
        console.line()
        for hint in _why_hints(found, number):
            console.line(hint)
    if answer.intake_problem and found.category != "intake":
        console.warn(f"Rotisserie intake problem: {answer.intake_problem}")
    if console.verbose:
        explanation = answer.explanation
        console.line()
        console.line("Dispatcher reasons, verbatim:")
        for raw in explanation.reasons:
            console.line(f"  {raw}")
        console.line(
            f"  open PRs with a worker {explanation.pr_wip}/{explanation.pr_wip_limit}, "
            f"review backlog {explanation.review_backlog}/{explanation.review_backlog_limit}, "
            f"intake {explanation.intake}"
        )
    console.link("Issue", context.url(f"/issues/{number}"))


def _why_hints(found: queue.Verdict, number: int) -> list[str]:
    if found.category in ("closed", "finished", "manual-only"):
        return []
    if found.category == "held":
        return [
            f"Take it over: baste run PROVIDER MODEL --target issue:{number} --take-over",
            f"Stop it:      baste cancel issue:{number}",
        ]
    if found.category == "claimed":
        return [
            "See who holds it:            baste leases",
            "Remove a stopped agent claim: baste revoke CLAIM_ID --reason WHY",
        ]
    if found.category in ("partial-pr", "needs-split", "pool-hold"):
        return []
    if found.category == "has-pr":
        return ["The pull request moves on through review, checks and repair."]
    if found.category == "dedicated-branch":
        return [
            "The dedicated branch's own automation owns the PR; the ordinary lane is held.",
            "Remove the marker or label only if an ordinary implementation PR is now correct.",
        ]
    setting = found.reasons[0].setting if found.reasons else None
    if setting:
        return [
            "Clear it:         baste unstick",
            f"Raise the limit:  baste settings {setting} N",
            f"Start it anyway: baste run PROVIDER MODEL --target issue:{number} --force",
        ]
    return [
        f"Start it anyway: baste run PROVIDER MODEL --target issue:{number} --force",
        "  (--force ignores the factory's limits and blocked/dependency labels)",
    ]


def _show_queue(console: Console, summary: queue.QueueSummary) -> None:
    ready = summary.ready
    held = summary.not_starting
    console.heading(f"Open issues ({len(summary.entries)})")
    console.line(f"{len(ready)} can start now.")
    if ready:
        rows = [
            [f"#{entry.issue}", entry.title if len(entry.title) <= 70 else entry.title[:69] + "…"]
            for entry in ready[:15]
        ]
        console.table(["Issue", "Title"], rows)
        if len(ready) > 15:
            console.line(f"  …and {len(ready) - 15} more")
    if held:
        console.line()
        console.line("Not starting:")
        for category, count in held.most_common():
            console.line(f"  {count:>4}  {CATEGORY_WORDS.get(category, category)}")
    if summary.board.intake_problem:
        console.line()
        console.warn(f"Rotisserie intake admits nothing: {summary.board.intake_problem}")
    console.line()
    if any(code in held for code in ("review-limit", "wip-limit", "backpressure")):
        console.line("Clear the backlog: baste unstick")
    console.line("Ask about one:     baste why issue:N")


def _snapshot(
    context: Context, via: str, timeout: float = bridge.FRONTIER_TIMEOUT
) -> dict[str, object]:
    """The ranked work list, read directly or through the installed workflow."""
    if via != "github":
        return frontier.capture(context.github, now=context.clock.now()).to_dict()
    context.console.waiting("Running the work-list workflow on GitHub")
    found = bridge.frontier(
        context.github, context.clock, started=context.progress, timeout=timeout
    )
    context.console.finish()
    return {**found.data, "bridge": found.summary()}


def _show_offers(console: Console, offers: Sequence[object], limit: int = 12) -> None:
    for offer in offers[:limit]:
        if not isinstance(offer, dict):
            continue
        holds = [str(reason) for reason in offer.get("hold_reasons") or []]
        state = "held" if holds else "candidate"
        console.line(
            f"  {offer.get('rank')}. {offer.get('target')} · {offer.get('action')} · {state}"
        )
        console.line(f"     {offer.get('title')}")
        for reason in holds[:2]:
            console.line(f"     Hold: {reason}")


def cmd_next(context: Context, arguments: argparse.Namespace) -> Outcome:
    try:
        data = _snapshot(context, arguments.via)
    except bridge.BridgeError as exc:
        return _bridge_failed(context, exc, "The work list could not be read")
    console = context.console
    store_checked = data.get("store_checked") is True
    caller = False
    if not store_checked and arguments.via != "github":
        caller = bridge.frontier_dispatchable(context.github)
    data = {
        **data,
        **ready_service.store_view(
            data,
            repository=context.repo,
            command="next",
            via=arguments.via,
            caller_dispatchable=caller,
        ),
    }
    retry = data.get("retry_command")
    heading = "Next meaningful factory work (read-only)"
    if not store_checked and arguments.via == "github":
        heading = (
            "Next meaningful factory work (read-only, store not checked — "
            "remote read did not return an authoritative result)"
        )
    elif not store_checked:
        heading = (
            "Next meaningful factory work (read-only, labels alone — "
            "factory store not read locally)"
        )
    console.heading(heading)
    if isinstance(retry, str) and retry:
        console.line(f"Retry with the store's view: {retry}")
    offers = data.get("offers")
    # A direct capture keeps offers as a tuple; a workflow's JSON has a list.
    offer_rows = offers if isinstance(offers, (list, tuple)) else []
    _show_offers(console, offer_rows)
    if not offer_rows and not store_checked:
        if arguments.via == "github":
            console.line(
                "Nothing claimable from labels alone — store not checked; "
                "the remote read did not return an authoritative result."
            )
        else:
            console.line("Nothing claimable from labels alone — factory store not read locally.")
    if data.get("authoritative_claim_available") is not True:
        console.warn("Lease authority is unavailable; all candidates are held.")
        console.line(str(data.get("authority_note") or ""))
    _show_bridge(console, data)
    console.line("This list never reserves work. A trusted fenced claim is required.")
    return Outcome(Result.COMPLETED, EXIT_OK, data)


def _show_bridge(console: Console, data: dict[str, object]) -> None:
    run = data.get("bridge")
    if isinstance(run, dict):
        console.line(f"  GitHub run: {run.get('url')}")


def _bridge_failed(context: Context, exc: bridge.BridgeError, what: str) -> Outcome:
    context.console.finish()
    context.console.fail(f"{what}: {exc}")
    data: dict[str, object] = {"status": "unknown", "reason": str(exc)}
    if exc.url:
        data["bridge"] = {"url": exc.url}
    return Outcome(Result.UNKNOWN, EXIT_CODES[Result.UNKNOWN], data)


def add_parser(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    explain = commands.add_parser(
        "why",
        aliases=["explain"],
        help="why the factory is or is not picking up an issue",
        description=(
            "Explain, from the dispatcher's own rules, why an issue would or would not be "
            "picked up right now. With no argument, summarize every open issue."
        ),
    )
    explain.add_argument("what", nargs="?", help="issue:N (or just N); omit for every open issue")
    _via(explain)
    _common(explain)

    next_work = commands.add_parser(
        "next",
        help="read the ranked work frontier for external agents (never claims work)",
        description=(
            "Inspect versioned, ranked controller candidates and all known holds. "
            "Store ownership is authoritative and unavailable lease evidence holds closed. "
            "The result is read-only; a separate trusted claim is required before work."
        ),
    )
    _via(next_work)
    _common(next_work)


COMMANDS = (
    Command("why", cmd_why),
    Command("explain", cmd_why),
    Command("next", cmd_next),
)
