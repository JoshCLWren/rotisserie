from __future__ import annotations

import argparse

from rotisserie.factory_console.commands._shared import Command, EXIT_OK, Outcome
from rotisserie.factory_console.context import Context, UsageError
from rotisserie.factory_console.service import migrations
from rotisserie.factory_console.tracker import Result

HELP = """\
Which numbered-migration versions main and the open factory PRs claim, and what is free.

  baste migrations

Run this before choosing a version for a new migration. The view reads the
adopter's [[migrations]] families from .rotisserie/config.toml on the
default branch (the Alembic default when none are declared), each family's
versions on that branch, and the migration files every open factory PR
adds. A version claimed on the default branch or by another PR is flagged
as a collision, with the next free version for new work and a renumber
target for each colliding PR (the lowest-numbered claimant keeps a
contended version that is free on the default branch). Families that
mint unique timestamp versions (for example refinery
``U<epoch>__slug.sql``) should never collide; this view is how a worker
verifies that up front. Read-only: a PR whose files cannot be read is
named in place instead of failing the view.
"""


def add_parser(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = commands.add_parser(
        "migrations",
        help=HELP.splitlines()[0],
        description=HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--repo", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    for flag in ("--json", "--verbose"):
        parser.add_argument(
            flag, action="store_true", default=argparse.SUPPRESS, help=argparse.SUPPRESS
        )


def _rows(value: object) -> list[dict[str, object]]:
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


def _strings(value: object) -> list[str]:
    return [str(item) for item in value] if isinstance(value, list) else []


def _show(context: Context, data: dict[str, object]) -> None:
    console = context.console
    branch = str(data.get("default_branch") or "main")
    console.heading(f"Numbered migrations on {branch}")
    if data.get("config_note"):
        console.note(str(data["config_note"]))
    for note in _strings(data.get("notes")):
        console.warn(note)
    for family in _rows(data.get("families")):
        console.heading(f"{family.get('name')} ({family.get('directory')})")
        versions = _strings(family.get("main_versions"))
        top = family.get("main_max")
        console.line(
            f"  {branch}: "
            + (f"{len(versions)} versions, highest {top}" if versions else "no versions yet")
        )
        files = _strings(family.get("main_files"))
        if files:
            console.line(f"  Latest: {', '.join(files[-3:])}")
        if family.get("listing_note"):
            console.warn(f"  {family['listing_note']}")
        if not family.get("ordered"):
            console.line("  No ordered versions in this family; nothing to allocate.")
        elif family.get("next_free") is not None:
            prefix = str(family.get("prefix") or "")
            if family.get("scheme") == "unique":
                console.line(
                    f"  Fresh unique number for new work: {prefix}{family['next_free']} "
                    "(epoch-style, minted at creation time; strictly above every "
                    "existing number, never reused)"
                )
            else:
                console.line(
                    f"  Next free for new work: {prefix}{family['next_free']} "
                    "(above the default branch and every open factory PR claim)"
                )
        if family.get("fixture_command"):
            console.line(
                f"  Fixture regeneration: {family['fixture_command']!r} (declared; "
                "the renumber helper runs it on --execute)"
            )
    collisions = _rows(data.get("collisions"))
    console.heading(f"Collisions ({len(collisions)})")
    if not collisions:
        console.ok(f"No version is claimed twice across {branch} and the open factory PRs.")
    for item in collisions:
        console.warn(str(item.get("text")))
    for pull in _rows(data.get("pulls")):
        console.line()
        console.line(
            f"  PR #{pull.get('pr')}  {pull.get('branch') or '-'}  "
            f"{str(pull.get('title') or '')[:70]}"
        )
        if pull.get("error"):
            console.warn(f"    could not read PR branches: {pull['error']}")
        for claim in _rows(pull.get("files")):
            console.line(f"    {console.dot} {claim.get('path')} ({claim.get('status') or '?'})")
        for note in _strings(pull.get("notes")):
            console.note(f"    {note}")
        for item in _rows(pull.get("suggestions")):
            prefix = str(item.get("prefix") or "")
            console.line(
                f"    Renumber {item.get('path')} "
                f"({prefix}{item.get('from_version')}) to {prefix}{item.get('to_version')} "
                "with .github/scripts/renumber_migration.py"
            )
    if data.get("truncated"):
        console.warn("The open-PR scan was truncated; collisions may be incomplete.")
    console.line()
    schemes = {str(family.get("scheme")) for family in _rows(data.get("families"))}
    if "unique" in schemes:
        console.note(
            "Before adding a migration, mint a fresh unique (epoch) number under the "
            "family's prefix — never reuse a number, and never take a sequential "
            "number in a unique-number family."
        )
    if "sequential" in schemes:
        console.note(
            "Before adding a migration in a sequential family, take the next free "
            "version above every claim; renumber a colliding PR before it parks "
            "in factory:migration-wait."
        )


def cmd_migrations(context: Context, arguments: argparse.Namespace) -> Outcome:
    try:
        data = migrations.read(context.github)
    except migrations.MigrationsUnavailableError as exc:
        raise UsageError(str(exc)) from None
    _show(context, data)
    return Outcome(Result.COMPLETED, EXIT_OK, data)


COMMANDS = (
    Command("migrations", cmd_migrations),
)
