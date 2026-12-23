"""Preview the shared issue parsers before a coordinator files an issue."""

from __future__ import annotations

import argparse
from pathlib import Path

from rotisserie.factory_console import runtime
from rotisserie.factory_console.commands._shared import EXIT_OK, Command, Outcome, _common
from rotisserie.factory_console.context import Context, UsageError
from rotisserie.factory_console.github import GitHubNotFoundError, label_names, obj, string
from rotisserie.factory_console.service import groom
from rotisserie.factory_console.tracker import Result


def add_parser(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = commands.add_parser(
        "lint", help="preview issue linkage, dependencies and static eligibility without writing"
    )
    parser.add_argument("target", nargs="?", help="filed issue:N")
    parser.add_argument("--body-file", type=Path, help="local draft issue body")
    parser.add_argument("--labels", help="comma-separated labels for a draft")
    _common(parser)


def cmd_lint(context: Context, arguments: argparse.Namespace) -> Outcome:
    target = arguments.target
    if bool(target) == bool(arguments.body_file):
        raise UsageError("Specify issue:N or --body-file f.md, not both.")
    if target:
        if arguments.labels is not None or not target.startswith("issue:"):
            raise UsageError("Use issue:N without --labels for a filed issue.")
        ref = target.removeprefix("issue:")
        if not ref.isdecimal() or int(ref) < 1:
            raise UsageError("Expected issue:N.")
        number = int(ref)
        row = obj(context.github.repo_api(f"issues/{number}"))
        if not row or "pull_request" in row or row.get("number") != number:
            raise UsageError("Expected a readable issue, not a pull request.")
        body = string(row, "body")
        labels = label_names(row)
        state = string(row, "state")
    else:
        number = 0
        try:
            body = arguments.body_file.read_text(encoding="utf-8")
        except OSError, UnicodeError:
            raise UsageError("Would-be issue body is not a readable UTF-8 file.") from None
        labels = {part.strip() for part in (arguments.labels or "").split(",") if part.strip()}
        state = "open"
    work = runtime.module("factory_work_policy")
    policy = runtime.module("factory_eligibility")
    dependencies = sorted(policy.parse_declared_dependencies(body))
    parents = list(groom._numbers(groom.PART_OF, body, not_self=number))
    closing = policy.explicit_closing_issue(body)
    warnings = []
    states: dict[int, str] = {}
    unresolved = set()
    for dependency in dependencies:
        if dependency == number:
            warnings.append(f"#{number} refers to itself; dispatch ignores that dependency.")
            continue
        try:
            item = obj(context.github.repo_api(f"issues/{dependency}"))
        except GitHubNotFoundError:
            item = {}
        if not item or "pull_request" in item or item.get("number") != dependency:
            states[dependency] = "unknown"
            unresolved.add(dependency)
            warnings.append(f"#{dependency} is missing or is not a readable issue.")
        elif string(item, "state") == "closed":
            if string(item, "state_reason") == "not_planned":
                states[dependency] = "closed-not-planned"
                unresolved.add(dependency)
                warnings.append(f"#{dependency} closed as not planned; confirm prerequisite.")
            else:
                states[dependency] = "closed"
        else:
            unresolved.add(dependency)
            states[dependency] = string(item, "state") or "unknown"
    if not work.priority_rank(labels):
        warnings.append("Missing recognized priority label.")
    verdict = policy.explain_issue_eligibility(
        number=number, state=state, labels=labels, body=body, open_numbers=unresolved
    )
    console = context.console
    console.line(f"Parent/partial references: {parents or 'none'}")
    console.line(f"Affirmative closing target: {closing or 'none'}")
    for dependency, status in states.items():
        console.line(f"Dependency #{dependency}: {status}")
    console.line("Labels: " + (", ".join(sorted(labels)) or "none"))
    console.line(f"Static eligibility: {'eligible' if verdict.eligible else 'blocked'}")
    for reason in verdict.reasons:
        console.line(f"  {reason}")
    for warning in warnings:
        console.warn(warning)
    console.note(
        "Static preview only: live leases, intake, active PRs and capacity require baste why."
    )
    return Outcome(
        Result.COMPLETED,
        EXIT_OK,
        {
            "parents": parents,
            "dependencies": [{"issue": n, "state": s} for n, s in states.items()],
            "closing": closing,
            "labels": sorted(labels),
            "static_eligible": verdict.eligible,
            "reasons": list(verdict.reasons),
            "warnings": warnings,
        },
    )


COMMANDS = (Command("lint", cmd_lint),)
