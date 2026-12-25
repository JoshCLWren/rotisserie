"""Preview the shared issue parsers before a coordinator files an issue."""

from __future__ import annotations

import argparse
import base64
import hashlib
import re
from pathlib import Path
from typing import cast
from urllib.parse import quote

from rotisserie.factory_console import runtime
from rotisserie.factory_console.commands._shared import EXIT_OK, Command, Outcome, _common
from rotisserie.factory_console.context import Context, UsageError
from rotisserie.factory_console.github import GitHubNotFoundError, label_names, obj, string
from rotisserie.factory_console.service import groom
from rotisserie.factory_console.service.external_handoff import _closed_issues
from rotisserie.factory_console.tracker import Result


def add_parser(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = commands.add_parser(
        "lint", help="preview issue linkage, dependencies and static eligibility without writing"
    )
    parser.add_argument("target", nargs="?", help="filed issue:N")
    parser.add_argument("--body-file", type=Path, help="local draft issue body")
    parser.add_argument("--labels", help="comma-separated labels for a draft")
    _common(parser)


def _selected_config(context: Context) -> tuple[dict[str, object], str]:
    """Read the selected adopter's config only at its observed default-branch commit."""
    github = context.github
    branch = string(obj(github.api(f"repos/{github.repo}")), "default_branch")
    if not branch:
        raise UsageError("Selected adopter configuration: default branch is unavailable.")
    revision = string(obj(github.repo_api(f"commits/{quote(branch, safe='')}")), "sha")
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise UsageError("Selected adopter configuration: default branch revision is unavailable.")
    path = ".rotisserie/config.toml"
    try:
        raw = obj(github.repo_api(f"contents/{path}?ref={revision}", final=revision))
    except GitHubNotFoundError:
        raise UsageError(
            "Selected adopter configuration is missing at the observed revision."
        ) from None
    encoded = string(raw, "content")
    try:
        contents = base64.b64decode("".join(encoded.splitlines()), validate=True)
    except ValueError:
        raise UsageError("Selected adopter configuration is not valid base64.") from None
    blob = hashlib.sha1(
        f"blob {len(contents)}\0".encode() + contents, usedforsecurity=False
    ).hexdigest()
    if (
        raw.get("type") != "file"
        or raw.get("path") != path
        or raw.get("encoding") != "base64"
        or raw.get("size") != len(contents)
        or raw.get("sha") != blob
    ):
        raise UsageError("Selected adopter configuration is incomplete at the observed revision.")
    adopter = runtime.module("factory_adopter")
    try:
        config = cast(dict[str, object], adopter.load_config(contents=contents))
    except adopter.AdopterConfigError:
        raise UsageError("Selected adopter configuration is invalid TOML.") from None
    return config, revision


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
    dependencies = sorted(policy.parse_declared_dependencies(body, repository=context.github.repo))
    parents = list(groom._numbers(groom.PART_OF, body, not_self=number))
    dispatch_nonclosing = sorted(policy.nonclosing_issue_numbers(body))
    closing = policy.explicit_closing_issue(body)
    # GitHub recognizes literal closing keywords independently of the factory's
    # affirmative closure parser. A negation does not cancel that native link.
    partials = {
        int(match.group(1))
        for match in groom.PART_OF.finditer(body)
        if match.group(0).casefold().startswith("part of")
    }
    warnings = [
        f"Potential GitHub auto-close: #{target} has a closing keyword and a Part of reference. "
        "This text can close the issue if used in a PR or commit. "
        f"Use 'Keep #{target} open' if the work is partial."
        for target in sorted(partials & _closed_issues(context.github.repo, body))
    ]
    states: dict[int, str] = {}
    # Dispatch holds work only for a prerequisite that is an open issue.
    open_issues: set[int] = set()
    not_held = "the factory will not wait for it"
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
            kind = "is a pull request" if "pull_request" in item else "is missing or unreadable"
            warnings.append(f"#{dependency} {kind}; {not_held}.")
        elif string(item, "state") == "closed":
            if string(item, "state_reason") == "not_planned":
                states[dependency] = "closed-not-planned"
                warnings.append(
                    f"#{dependency} closed as not planned; {not_held}. Confirm prerequisite."
                )
            else:
                states[dependency] = "closed"
        else:
            open_issues.add(dependency)
            states[dependency] = string(item, "state") or "unknown"
    config, revision = _selected_config(context)
    if not work.priority_rank(labels, config=config):
        warnings.append("Missing recognized priority label.")
    verdict = policy.explain_issue_eligibility(
        number=number,
        state=state,
        labels=labels,
        body=body,
        open_numbers=open_issues,
        repository=context.github.repo,
    )
    console = context.console
    console.line(f"Priority configuration revision: {revision}")
    console.line(f"Groom parent/link references: {parents or 'none'}")
    console.line(f"Dispatch nonclosing references: {dispatch_nonclosing or 'none'}")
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
            "dispatch_nonclosing": dispatch_nonclosing,
            "dependencies": [{"issue": n, "state": s} for n, s in states.items()],
            "closing": closing,
            "labels": sorted(labels),
            "priority_config_revision": revision,
            "static_eligible": verdict.eligible,
            "reasons": list(verdict.reasons),
            "warnings": warnings,
        },
    )


COMMANDS = (Command("lint", cmd_lint),)
CLI_ONLY = {
    "lint": (
        "pre-filing diagnostics on a body file on the operator's computer; "
        "a browser must not be able to request arbitrary local file reads. "
        "The existing why control remains the filed issue's live eligibility view."
    ),
}
