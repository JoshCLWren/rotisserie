"""Drop targeted wakeups that cannot do anything before they take a dispatch lane.

Dispatcher runs queue per target lane, so a burst of wakeups for targets the
pool would only defer (a merged PR, an issue whose declared prerequisite is
still open, an epic) still delays real dispatch for that target behind it.
This check runs in its own job without that lane and without the store. It
only reads GitHub and it never writes, so lease safety is unchanged.

It skips a target only when the normal pool is certain to defer it:

- the issue or PR is closed or merged;
- the body carries the structured manual-only directive;
- the issue is an acceptance parent;
- the issue declares a prerequisite issue that is still open;
- another round already owns the target: an active owner label
  (``factory:local``, ``factory:<worker>``, or an outside ``agent:*``
  claim) with activity inside the fixed lease TTL. That wakeup is a
  duplicate of work already dispatched (#707); coalescing it here
  keeps a second coordinator round from racing the first. The store
  lease stays the only authority: a stale owner label, or one with
  no readable activity time, still runs so the locked pool can
  reconcile an expired lease instead of stranding the target.

Anything else, including a read error, lets the locked dispatch run as before.
"""

from __future__ import annotations

import argparse
import importlib
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# Same lookup as factory_work_policy_base, without its adopter-config imports:
# the staged canonical module first, else the shared scripts/ module.
_here = Path(__file__).resolve().parent
_eligibility_dir = _here if (_here / "factory_eligibility.py").is_file() else _here.parents[1] / "scripts"
sys.path.insert(0, str(_eligibility_dir))
policy = importlib.import_module("factory_eligibility")

TARGET_RE = re.compile(r"^(issue|pr):([1-9][0-9]*)$")

# Active owner projection: a numbered factory worker, the local lane,
# or an outside agent claim. factory:unowned and factory:claimed (a
# claim request, not an owner) do not count.
ACTIVE_OWNER_RE = re.compile(r"^(?:factory:(?:local|[1-9][0-9]*)|agent:.+)$")

# Matches FIXED_LEASE_TTL_SECONDS in factory_work_policy_base. Activity
# older than one lease TTL may be an expired lease whose label was
# never reconciled, so the locked pool decides those.
OWNER_FRESH_SECONDS = 7500


def _active_owner(item: Mapping[str, Any]) -> str | None:
    for label in item.get("labels") or []:
        name = label.get("name") if isinstance(label, Mapping) else label
        if name and ACTIVE_OWNER_RE.fullmatch(str(name)):
            return str(name)
    return None


def _owner_is_fresh(item: Mapping[str, Any], now: datetime) -> bool:
    raw = str(item.get("updated_at") or "")
    try:
        updated = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return False
    if updated.tzinfo is None:
        updated = updated.replace(tzinfo=UTC)
    return 0 <= (now - updated).total_seconds() <= OWNER_FRESH_SECONDS

Fetch = Callable[[int], Mapping[str, Any]]


def decide(
    target: str,
    fetch: Fetch,
    repository: str | None = None,
    now: datetime | None = None,
) -> tuple[bool, str]:
    """Return whether the locked dispatch should run, and why.

    Args:
        target: The caller's ``target`` input, e.g. ``issue:12`` or ``pr:7``.
        fetch: Reads one issue or PR from the GitHub issues API by number.

    Returns:
        ``(True, reason)`` to run the dispatch, ``(False, reason)`` to skip it.
    """
    match = TARGET_RE.fullmatch(target.strip())
    if match is None:
        return True, f"target {target!r} is not a plain issue or PR; the dispatcher decides"
    kind, number = match.group(1), int(match.group(2))
    item = fetch(number)
    if str(item.get("state") or "").lower() != "open":
        return False, f"{kind}:{number} is closed"
    body = str(item.get("body") or "")
    if policy.is_manual_only(body):
        return False, f"{kind}:{number} is manual-only"
    owner = _active_owner(item)
    if owner and _owner_is_fresh(item, now or datetime.now(UTC)):
        return False, (
            f"{kind}:{number} already owned by {owner} with recent activity; "
            "duplicate wakeup coalesced (#707 dedupe check)"
        )
    if kind == "pr" or "pull_request" in item:
        return True, f"{kind}:{number} is open"
    if policy.is_acceptance_parent(body):
        return False, f"issue:{number} is an acceptance parent"
    for blocker in sorted(policy.parse_declared_dependencies(body, repository) - {number}):
        found = fetch(blocker)
        # Only an open issue holds work; an open PR or a closed issue does not.
        if "pull_request" not in found and str(found.get("state") or "").lower() == "open":
            return False, f"issue:{number} waits on open prerequisite #{blocker}"
    return True, f"issue:{number} has no open declared prerequisite"


def github_fetch(repo: str) -> Fetch:
    """Read issues and PRs through the GitHub CLI's issues endpoint."""

    def fetch(number: int) -> Mapping[str, Any]:
        result = subprocess.run(
            ["gh", "api", f"repos/{repo}/issues/{number}"],
            check=True,
            capture_output=True,
            text=True,
            timeout=60,
        )
        decoded = json.loads(result.stdout)
        if not isinstance(decoded, dict):
            raise ValueError(f"unexpected issues API payload for #{number}")
        return decoded

    return fetch


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", required=True)
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    args = parser.parse_args(argv)
    try:
        run, reason = decide(args.target, github_fetch(args.repo), args.repo)
    except Exception as exc:  # noqa: BLE001 - any read failure must fail open
        run, reason = True, f"precheck could not read the target ({type(exc).__name__}); the dispatcher decides"
    verdict = "true" if run else "false"
    print(f"[dispatch-precheck] run={verdict}: {reason}")
    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with Path(output).open("a", encoding="utf-8") as handle:
            handle.write(f"run={verdict}\n")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary and not run:
        with Path(summary).open("a", encoding="utf-8") as handle:
            handle.write(f"Skipped before the dispatch lock: {reason}\n")
    return 0


if __name__ == "__main__":
    with __import__("contextlib").suppress(ImportError):
        __import__("factory_crash").install()
    sys.exit(main())
