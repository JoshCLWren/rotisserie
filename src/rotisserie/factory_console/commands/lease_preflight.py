"""One explicit lease verdict before a review or merge dispatch starts.

Empty owner labels are not proof that no lease exists: labels are only a
projection of store state, and a claim controller that failed at startup
publishes no report at all. A lane therefore starts only with one of three
verdicts:

- ``clear``: the factory store answered for the exact target and holds no
  active lease on it.
- ``held-by-<holder>``: an active lease or outside claim holds the target.
- ``unavailable-with-evidence-<reason>``: the store could not be read, or the
  answer came from owner labels. A merge then routes through the canonical
  ready-merge drain instead of merging from the lane.

The verdict is read-only. It never claims, renews, releases or labels.
"""

from __future__ import annotations

import argparse
import re
from collections.abc import Mapping, Sequence

from rotisserie.factory_console.commands._shared import EXIT_OK, Outcome, _rows, _split_target
from rotisserie.factory_console.context import Context, UsageError
from rotisserie.factory_console.service import bridge, claimops
from rotisserie.factory_console.service import sync as branch_sync
from rotisserie.factory_console.tracker import EXIT_CODES, Result
from rotisserie.factory_console.ui import Console

CLEAR = "clear"
HELD = "held"
UNAVAILABLE = "unavailable"


def add_parser(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register ``baste leases``; kept here so the CLI parser stays within its cap."""
    from rotisserie.factory_console.commands.parser_insight import _common, _via

    holds = commands.add_parser(
        "leases",
        help="who holds which factory item (store leases, or owner labels without the store)",
    )
    holds.add_argument("what", nargs="*", help="pr:N or issue:N (default: every lease)")
    holds.add_argument(
        "--release-expired",
        action="store_true",
        help="delete lease rows that expired over an hour ago (never an active claim)",
    )
    holds.add_argument(
        "--verdict",
        action="store_true",
        help=(
            "print one explicit LEASE_VERDICT line (clear, held-by-<holder>, or "
            "unavailable-with-evidence-<reason>) instead of the lease table; "
            "empty owner labels are never proof of no lease"
        ),
    )
    _via(holds)
    _common(holds)


def _slug(value: object, limit: int = 80) -> str:
    text = re.sub(r"[^a-z0-9]+", "-", str(value or "").lower()).strip("-")
    return (text or "unknown")[:limit].strip("-") or "unknown"


def _number(value: object) -> int | None:
    match = re.fullmatch(r"#([1-9][0-9]*)", str(value or ""))
    return int(match.group(1)) if match else None


def clear(targets: Sequence[str], *, source: str = "neon") -> dict[str, object]:
    """The store answered and holds nothing active on these exact targets."""
    return {"verdict": CLEAR, "kind": CLEAR, "targets": list(targets), "source": source}


def held(holder: object, *, target: str = "") -> dict[str, object]:
    """Another lane holds the target; this lane must not start."""
    return {
        "verdict": f"held-by-{_slug(holder)}",
        "kind": HELD,
        "holder": str(holder or "unknown"),
        "target": target,
    }


def unavailable(reason: object, *, url: str = "", source: str = "") -> dict[str, object]:
    """No trustworthy answer: name the evidence instead of implying no lease."""
    text = str(reason or "no reason was reported")
    return {
        "verdict": f"unavailable-with-evidence-{_slug(text)}",
        "kind": UNAVAILABLE,
        "evidence": text,
        "source": source,
        "url": url,
    }


def verdict(report: Mapping[str, object], targets: Sequence[str]) -> dict[str, object]:
    """Map one lease report to a verdict; owner labels alone are never ``clear``."""
    wanted = {_split_target(item)[1] for item in targets}
    source = str(report.get("source") or "")
    note = str(report.get("note") or "")
    reason = str(report.get("reason") or "")
    summary = report.get("bridge")
    url = str(summary.get("url") or "") if isinstance(summary, Mapping) else ""
    evidence = report.get("evidence")
    if isinstance(evidence, Mapping):
        url = url or str(evidence.get("run_url") or "")
    active = [
        row
        for row in _rows(report.get("rows"))
        if row.get("active") and _number(row.get("target")) in wanted
    ]
    if active:
        row = active[0]
        return held(row.get("holder"), target=str(row.get("target") or ""))
    if source == "neon":
        return clear(targets)
    if source == "labels":
        return unavailable(
            note or "the factory store was not read; owner labels are not proof of no lease",
            source=source,
            url=url,
        )
    return unavailable(
        reason or f"the lease read returned no source ({source or 'missing'})",
        source=source,
        url=url,
    )


def _show(console: Console, found: Mapping[str, object]) -> None:
    console.line(f"LEASE_VERDICT={found.get('verdict')}")
    if found.get("kind") == HELD:
        console.warn(f"held by {found.get('holder')}")
    elif found.get("kind") == UNAVAILABLE:
        console.warn(str(found.get("evidence") or "the lease could not be read"))
        if found.get("url"):
            console.link("Run", str(found["url"]))


def command(context: Context, arguments: argparse.Namespace) -> Outcome:
    """``baste leases ... --verdict``: print one verdict line and stop on any hold."""
    console = context.console
    targets = list(arguments.what)
    if getattr(arguments, "release_expired", False):
        raise UsageError("leases --verdict is read-only; drop --release-expired")
    if not targets:
        raise UsageError("leases --verdict needs at least one issue:N or pr:N target")
    numbers = [_split_target(value)[1] for value in targets]
    if arguments.via == "github":
        console.waiting("Reading store leases through the label claim workflow on GitHub")
        try:
            report = claimops.leases(
                context.github, context.clock, targets, started=context.progress
            )
        except bridge.BridgeError as exc:
            console.finish()
            found = unavailable(str(exc), url=exc.url)
            _show(console, found)
            return Outcome(Result.UNKNOWN, EXIT_CODES[Result.UNKNOWN], found)
        console.finish()
    else:
        report = branch_sync.lease_report(
            context.github, numbers=numbers, owners=True
        ).to_dict()
    found = verdict(report, targets)
    _show(console, found)
    if found["kind"] == UNAVAILABLE:
        return Outcome(Result.UNKNOWN, EXIT_CODES[Result.UNKNOWN], found)
    if found["kind"] == HELD:
        return Outcome(Result.NO_WORK, EXIT_CODES[Result.NO_WORK], found)
    return Outcome(Result.COMPLETED, EXIT_OK, found)
