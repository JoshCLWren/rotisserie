from __future__ import annotations

import argparse
from datetime import datetime

from rotisserie.factory_console.commands._shared import EXIT_OK, Command, Outcome, _common
from rotisserie.factory_console.commands.status import parse_since
from rotisserie.factory_console.context import Context, UsageError
from rotisserie.factory_console.github import GitHubError
from rotisserie.factory_console.service import crashes
from rotisserie.factory_console.service import scorecard as card
from rotisserie.factory_console.service.sync import store_configured
from rotisserie.factory_console.tracker import Result
from rotisserie.factory_console.ui import Console, local_time

HELP = """\
Factory scorecard: leading indicators of collisions and stalls, in one table.

  baste scorecard                 the last 24 hours
  baste scorecard --since 7d      a longer window
  baste scorecard --json          one machine-readable document

This is not a delivery report. Success is collisions that never happened, so it
tracks the early signals that predict them. Every number states its window and
its method. If the console cannot read a metric, it reports "unknown", never zero.

Metrics, over factory pull requests merged in the window unless said otherwise:

  1. Time to merge (median / p90)
     created_at to merged_at for every merged factory PR. Nearest-rank p90.
     One listing of the 100 most recently updated closed PRs, so a busier
     window than that page is reported as truncated.

  2. Oldest open PR (now)
     Age and factory stage label of the oldest open factory PR, from one
     oldest-first GraphQL read (REST fallback: one ascending listing).

  3. Oldest open issue (now)
     Age and factory stage label of the oldest open issue, from one
     oldest-first GraphQL read (REST fallback: one ascending listing).

  4. Re-merge rounds per PR (median / worst)
     Merge commits on each sampled PR's final head: two or more parents and a
     message starting "Merge ". A factory branch only merges its base, so each
     one is a main sync. The sample uses the newest 12 merged PRs. The worst row names its PR.

  5. Approvals invalidated by a no-op sync
     Trusted approval markers for a specific head SHA are compared with the final head. A PR
     counts when an approved head is an ancestor and every commit after it is a
     main-sync merge. This is a proxy: a sync can still carry a fix from main.

  6. Collision repairs per merged change
     Entries onto the factory:merge-conflict label in each sampled PR's
     timeline, per sampled PR and in total. This is a proxy: it counts entries
     into conflict repair, not proof the repair succeeded.

  7. Dispatcher crashes (fingerprints / occurrences)
     The existing crash groups, recounted over the window and grouped by
     fingerprint. Dispatcher groups lead and other scripts stay in the total.

  8. Quota exhaustion events
     Unknown until the rate-limit lane lands an explicit quota-exhaustion
     state. The metric does not count throttles as exhaustions. Such a count is a guess.

The console uses bounded reads. It reads one closed-PR listing, one oldest-first read
for open items, and the already-published crash groups. It makes one batched GraphQL
read for the newest 12 sampled PRs (commits, comments and label timeline). If GraphQL is
unavailable, three REST reads per sampled PR replace it. When the REST quota
left to this credential cannot pay for them, the depth sample shrinks and says
so.
"""


def add_parser(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = commands.add_parser(
        "scorecard",
        help=HELP.splitlines()[0],
        description=HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--since", default="24h", help="window for merged changes (24h default, also accepts 7d)"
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


def _crash_evidence(context: Context, since: datetime, hours: int) -> card.CrashEvidence:
    try:
        data = (
            crashes.live(context.repo, hours)
            if store_configured()
            else crashes.published(context.github)
        )
    except (crashes.CrashesUnavailableError, GitHubError) as exc:
        return card.CrashEvidence(
            None, "", f"Crash groups are unavailable ({exc}); this metric is unknown."
        )
    if data.get("source") == "published" and not data.get("published"):
        return card.CrashEvidence(
            None, "published", "No crash groups have been published yet; unknown, not zero."
        )
    groups = crashes.within(list(data.get("groups") or []), since)
    note = ""
    if data.get("source") == "published":
        kept = int(data.get("window_hours") or crashes.PUBLISHED_HOURS)
        if hours > kept:
            note = (
                f"Crash groups cover only the status page's {kept}h window; "
                "a longer --since undercounts them."
            )
    return card.CrashEvidence(tuple(groups), str(data.get("source") or ""), note)


def _show(console: Console, found: card.Scorecard, evidence: card.CrashEvidence) -> None:
    console.heading(f"Factory scorecard, last {found.window}")
    console.note("Leading indicators of collisions and stalls, not delivery volume.")
    merged = "unknown" if found.merged is None else str(found.merged)
    console.note(
        f"{merged} factory PR(s) merged; {found.sampled} read in depth; "
        f"window {local_time(found.since)} to {local_time(found.now)}"
    )
    console.table(
        ["Metric", "Value", "Window", "Method"],
        [[metric.label, metric.value, metric.window, metric.brief] for metric in found.metrics],
    )
    for group in (evidence.groups or ())[:5]:
        console.note(
            f"👥 {crashes.headline(group)} — {group.get('count')} time(s), "
            f"{crashes.where_ran(group) or 'unknown workflow'}"
        )
    for note in found.notes:
        console.warn(note)


def cmd_scorecard(context: Context, arguments: argparse.Namespace) -> Outcome:
    console = context.console
    now = context.clock.now()
    since = _since(arguments.since, now)
    hours = max(1, round((now - since).total_seconds() / 3600))
    console.waiting("Reading merged factory pull requests and the window's crashes")
    evidence = _crash_evidence(context, since, hours)
    found = card.read(
        context.github, now=now, since=since, window=str(arguments.since), crashes=evidence
    )
    console.finish()
    _show(console, found, evidence)
    return Outcome(Result.COMPLETED, EXIT_OK, found.to_dict())


COMMANDS = (Command("scorecard", cmd_scorecard),)
