"""Recover open dependents on issue closure, with hourly catch-up independent of merge history."""

from __future__ import annotations

import argparse
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

import factory_deps as deps
import factory_recovery_fence as fence
import factory_state_ledger as ledger
from factory_claim_label_write import BLOCKED_STAGE, OTHER_HOLDS, _NEEDS_HUMAN_RE
from factory_label_policy import CLAIM_REQUEST_GRACE_SECONDS
from factory_self_heal import GhCli, labels
from factory_work_policy import agent_hold, is_acceptance_parent, is_manual_only, owner_of

ORPHAN = {"factory:building", "factory:claimed"}


def candidates(row: dict[str, Any], now: datetime) -> set[str]:
    names = labels(row)
    if (row.get("state") != "open" or "pull_request" in row or "factory" not in names
            or names & (OTHER_HOLDS | {"factory:override"}) or agent_hold(names)
            or owner_of(names) not in (None, "factory:unowned")
            or is_manual_only(row.get("body")) or is_acceptance_parent(row.get("body"))):
        return set()
    remove = names & {BLOCKED_STAGE}
    if names & ORPHAN:
        stamp = row.get("updated_at")
        if not stamp:
            return set()
        since = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        if (now - since).total_seconds() < CLAIM_REQUEST_GRACE_SECONDS:
            return set()
        remove |= names & ORPHAN
    return remove


def pages(hub: GhCli, route: str) -> list[dict[str, Any]]:
    result = hub.api(route, "--paginate", "--slurp")
    if not isinstance(result, list) or any(not isinstance(page, list) for page in result):
        raise ValueError(f"incomplete GitHub pagination: {route}")
    return [row for page in result for row in page]


def recover(hub: GhCli, now: datetime, closed: int | None = None) -> list[int]:
    if not ledger.enabled():
        return []
    if closed is not None and hub.api(f"issues/{closed}").get("state") != "closed":
        return []  # Late event after reopening.
    rows = pages(hub, "issues?state=open&per_page=100")
    by_number = {row["number"]: row for row in rows}
    stored = deps.read_links(hub.repo)
    if len(stored) >= deps.MAX_LINKS:
        raise RuntimeError("dependency inventory reached its read bound; no recovery writes")
    links = set(stored) | deps.issue_body_links((row for row in rows if "pull_request" not in row), hub.repo)
    # Include closed endpoints here: Graph.blockers then gives the complete set
    # whose state must be positively confirmed, not merely absent from a window.
    numbers = set(by_number) | {edge.src for edge in links} | {edge.dst for edge in links}
    obligations = deps.Graph(links, numbers)
    current = deps.Graph(links, set(by_number))
    direct = ({row["number"] for row in pages(hub, f"issues/{closed}/dependencies/blocking?per_page=100")}
              if closed is not None else set())
    repaired = []
    for number, snapshot in by_number.items():
        if closed is not None and number not in direct and closed not in obligations.blockers(number):
            continue
        if not candidates(snapshot, now):
            continue
        with fence.reserve(hub.repo, number) as owns:
            if not owns():
                continue
            live = hub.api(f"issues/{number}")
            if live.get("updated_at") != snapshot.get("updated_at") or live.get("body") != snapshot.get("body"):
                continue
            remove = candidates(live, now)
            if not remove:
                continue
            if any(_NEEDS_HUMAN_RE.search(str(c.get("body", ""))) for c in hub.comments(number)):
                continue
            if BLOCKED_STAGE in remove:
                native = pages(hub, f"issues/{number}/dependencies/blocked_by?per_page=100")
                known = obligations.blockers(number)
                if ((not known and not native and number not in direct) or current.held(number)
                        or any(row["state"] != "closed" for row in native)
                        or any(hub.api(f"issues/{n}").get("state") != "closed"
                               for n in known)):
                    remove.discard(BLOCKED_STAGE)
            if not remove:
                continue
            # Never replay a full label set: preserve unrelated concurrent additions.
            fresh = hub.api(f"issues/{number}")
            if fresh != live:
                continue
            for name in sorted(remove):
                if not owns():
                    break
                hub.api(f"issues/{number}/labels/{quote(name, safe='')}", "--method", "DELETE")
            else:
                repaired.append(number)
    return repaired


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--closed", type=int)
    args = parser.parse_args()
    print(recover(GhCli(args.repo), datetime.now(UTC), args.closed))


if __name__ == "__main__":
    with __import__("contextlib").suppress(ImportError):
        __import__("factory_crash").install()
    main()
