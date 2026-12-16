from __future__ import annotations

import argparse
import os
from datetime import datetime

from rotisserie.factory_console import runtime, work
from rotisserie.factory_console.commands._shared import EXIT_OK, Outcome
from rotisserie.factory_console.commands.parser_insight import _common
from rotisserie.factory_console.context import Context, UsageError
from rotisserie.factory_console.github import GitHub, GitHubError
from rotisserie.factory_console.service import doctor, main_health, pull_backlog, refill
from rotisserie.factory_console.tracker import Result
from rotisserie.factory_console.ui import Console, duration

READ_TIMEOUT = 30.0
MAIN_TIMEOUT = 10.0
DEFAULT_TARGET = 12
TARGET_ENV = "FACTORY_HOT_TARGET"

HELP = """\
One read that keeps a coordinator's local worker lanes hot.

  baste refill                  claims against the hot target, the claimable
                                queue, the next dispatch per lane, stale claims
  baste refill --target 16      a different hot target
  FACTORY_HOT_TARGET=16 baste refill
  baste refill --json           one JSON document

Local claims are open items labelled factory:local, with their via: model and
activity age. The claimable queue reuses baste prs classification: needs-repair
(conflict, changes requested, failing checks or a rejected gate), needs-review,
and ready-to-merge, each oldest first and without a numeric owner or a fresh
local claim. The dispatch list alternates implementer models for repair items
and codex/claude-sonnet lanes for review items; Ember is never a reviewer.
A local claim with no update for over 60 minutes is marked STALE-RELEASE.
Reads are bounded: a field that cannot be read says unknown instead of hanging.
Read-only: it claims and dispatches nothing.
"""


def add_parser(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = commands.add_parser(
        "refill",
        help="keep local worker lanes hot: claims, claimable queue, next dispatch",
        description=HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--target",
        type=int,
        default=None,
        help=f"hot local claim target (default {DEFAULT_TARGET}, or ${TARGET_ENV})",
    )
    _common(parser)


def _target(value: int | None) -> int:
    if value is None:
        raw = os.environ.get(TARGET_ENV, "").strip()
        if not raw:
            return DEFAULT_TARGET
        try:
            value = int(raw)
        except ValueError:
            raise UsageError(f"{TARGET_ENV} must be a whole number, not {raw!r}.") from None
    if value < 1:
        raise UsageError("--target must be 1 or more.")
    return value


def _pulls(
    github: GitHub, *, now: datetime, degraded: list[str]
) -> tuple[tuple[pull_backlog.Pull, ...], bool]:
    try:
        rows, truncated = pull_backlog.open_pulls(github)
    except (GitHubError, ValueError) as exc:
        degraded.append(f"pull requests: unknown ({exc})")
        return (), False
    return pull_backlog.classify_rows(rows, now=now), truncated


def _items(github: GitHub, *, degraded: list[str]) -> list[work.Item]:
    try:
        return work.open_items(github)
    except GitHubError as exc:
        degraded.append(f"local claims: unknown ({exc})")
        return []


def _main(
    context: Context,
    *,
    degraded: list[str],
    ready: int,
    main_breakage: int,
    labeled_ready: int,
    unlabeled_ready: int,
) -> dict[str, object]:
    """Main verification, bounded and optional: a failure is unknown, not fatal."""
    github = context.github
    saved = github.timeout
    github.timeout = min(saved, MAIN_TIMEOUT)
    try:
        health = main_health.assess(github)
        finding = doctor.main_verification(github, health)
    except (GitHubError, runtime.RuntimeUnavailableError, ValueError) as exc:
        degraded.append(f"main verification: unknown ({exc})")
        return {
            "state": "unknown",
            "detail": str(exc),
            "caution": refill.main_caution("unknown", ready=ready),
        }
    finally:
        github.timeout = saved
    return {
        "state": health.state,
        "detail": finding.text,
        "caution": refill.main_caution(
            health.state,
            ready=ready,
            main_breakage=main_breakage,
            labeled_ready=labeled_ready,
            unlabeled_ready=unlabeled_ready,
        ),
    }


def cmd_refill(context: Context, arguments: argparse.Namespace) -> Outcome:
    console = context.console
    now = context.clock.now()
    target = _target(arguments.target)
    github = context.github
    saved = github.timeout
    github.timeout = min(saved, READ_TIMEOUT)
    degraded: list[str] = []
    try:
        console.waiting("Reading open pull requests and local claims")
        pulls, truncated = _pulls(github, now=now, degraded=degraded)
        items = _items(github, degraded=degraded)
    finally:
        github.timeout = saved
        console.finish()
    claims = refill.local_claims(items, now=now)
    fresh = frozenset(
        int(claim.target.split(":", 1)[1])
        for claim in claims
        if not claim.stale and claim.target.startswith("pr:")
    )
    groups = refill.queue_groups(pulls, fresh_local=fresh)
    ready = groups["ready-to-merge"]
    # A main-breakage fix is usually still needs-review (or locally claimed),
    # not ready-to-merge: count every open main-breakage pull, or a red main
    # would report that no fix is waiting while the fix sits in the queue.
    breakage = sum(1 for row in pulls if "main-breakage" in row.labels)
    labeled_ready, unlabeled_ready = refill.ready_breakage_counts(pulls)
    suggestions = refill.dispatch(groups, limit=target)
    main = _main(
        context,
        degraded=degraded,
        ready=len(ready),
        main_breakage=breakage,
        labeled_ready=labeled_ready,
        unlabeled_ready=unlabeled_ready,
    )
    hot = refill.hot(claims, target)
    stale = tuple(claim for claim in claims if claim.stale)
    data: dict[str, object] = {
        "target": target,
        "hot": hot,
        "claims": [claim.to_dict() for claim in claims],
        "stale": [claim.to_dict() for claim in stale],
        "queue": {name: [row.to_dict() for row in rows] for name, rows in groups.items()},
        "queue_counts": {name: len(rows) for name, rows in groups.items()},
        "dispatch": [row.to_dict() for row in suggestions],
        "main": main,
        "degraded": degraded,
        "truncated": truncated,
    }
    _show(console, hot, claims, groups, suggestions, main, degraded, truncated)
    return Outcome(Result.COMPLETED, EXIT_OK, data)


def _age(hours: float) -> str:
    return duration(hours * 3600)


def _show(
    console: Console,
    hot: dict[str, int],
    claims: tuple[refill.LocalClaim, ...],
    groups: dict[str, tuple[refill.Queued, ...]],
    suggestions: tuple[refill.Suggestion, ...],
    main: dict[str, object],
    degraded: list[str],
    truncated: bool,
) -> None:
    gap = f"  ({hot['gap']} to fill)" if hot["gap"] else "  (full)"
    console.heading(f"Hot lanes {hot['count']}/{hot['target']}{gap}")
    if claims:
        console.table(
            ["Item", "Via model", "Age", "Labels"],
            [
                [
                    claim.target,
                    claim.via or "no via: label",
                    "unknown" if claim.age_minutes is None else _age(claim.age_minutes / 60),
                    ", ".join(claim.labels[:5]),
                ]
                for claim in claims
            ],
        )
    else:
        console.line("No local claims.")

    for claim in claims:
        if claim.stale:
            age = "unknown" if claim.age_minutes is None else _age(claim.age_minutes / 60)
            console.warn(
                f"{claim.target} STALE-RELEASE",
                f"no update in {age}; check the worker, then release the claim",
            )

    total = sum(len(rows) for rows in groups.values())
    console.heading(f"Claimable queue ({total})")
    if not total:
        console.line("Nothing claimable: every open factory PR is held or has no next action.")
    for name in refill.GROUP_ORDER:
        rows = groups[name]
        if not rows:
            continue
        console.line(console.bold(f"{name} ({len(rows)})"))
        console.table(
            ["Item", "Age", "Blocker", "Labels", "Title"],
            [
                [
                    row.target,
                    _age(row.age_hours),
                    row.blocker,
                    ", ".join(row.labels)[:40],
                    row.title[:60],
                ]
                for row in rows
            ],
        )

    console.heading(f"Dispatch next ({len(suggestions)})")
    if suggestions:
        console.table(
            ["#", "Item", "Lane", "Model", "Age"],
            [
                [
                    str(index),
                    row.target,
                    row.lane,
                    row.model or "merge drain",
                    _age(row.age_hours),
                ]
                for index, row in enumerate(suggestions, 1)
            ],
        )
        console.note("Review items use codex/claude-sonnet lanes; Ember is never a reviewer.")
    else:
        console.line("No dispatch: the queue is empty.")

    caution = str(main.get("caution") or "")
    state = str(main.get("state") or "unknown")
    if state == "red":
        console.fail(caution)
    elif state == "green":
        console.ok(caution)
    else:
        console.warn(caution)
    for note in degraded:
        console.warn(note)
    if truncated:
        console.warn("GitHub has more open pull requests than one page; counts are a floor.")
    console.line()
    console.note("One item: baste why pr:N · one PR: baste checks pr:N · dispatch: baste run")
