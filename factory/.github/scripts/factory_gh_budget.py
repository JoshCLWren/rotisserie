#!/usr/bin/env python3
"""One pass's GitHub API budget: guard it, detect exhaustion, keep the reset time, degrade.

Three distinct, honest states replace the generic crash:

``budget_low``
    The shared guard refused a bulk read while the installation's remaining
    REST quota is below ``FLOOR``. The pass keeps its cheap work (writes and
    single-target reads), reports which query it skipped, and exits non-fatally.
``budget_exhausted``
    GitHub itself refused a call (``gh: API rate limit exceeded for
    installation ID 12345. (HTTP 403)``). Nothing can succeed before the window
    resets, so the call is never retried; the pass keeps the work it already
    finished and reports the reset time.

Both are :class:`factory_crash.GitHubCallError` subclasses, so a per-item pass
keeps the items it already processed, and a pass that cannot finish reports the
reason instead of dying. The reset time comes from the refusal text when it
names one (``retry-after``, ``x-ratelimit-reset``); otherwise one
``gh api rate_limit`` read answers. GitHub documents that endpoint does not
spend the REST budget, and the answer is memoized for the process, so one pass
asks at most once.

``FLOOR`` is 450 requests, the same reserve the dispatcher already documents
before it stops dispatching workers and defers the roster to ``reset + 15s``
(fixed-model-factory-dispatch.yml). Reusing that number means the guard trips
inside a pass exactly when the outer dispatcher would stop too, instead of
inventing a second threshold; below it a pass still has room to finish its
bounded writes (label PUTs plus readbacks, about 40 requests at entry cap 8).
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from typing import Any

import factory_crash

FLOOR = 450
FLOOR_SETTING = "FACTORY_GH_BUDGET_FLOOR"
GUARD_SETTING = "FACTORY_GH_BUDGET_GUARD"
EXHAUSTED = re.compile(
    r"api rate limit exceeded|rate limit exceeded for (?:installation|user)|"
    r"graphql[^\n]*rate limit",
    re.IGNORECASE,
)
NAMED_RESET = re.compile(
    r"(?:retry[- ]after|x-ratelimit-reset|resets? (?:at|in))[:= ]+(\d{1,13})", re.IGNORECASE
)
PROBE_TIMEOUT = 20
_QUOTA: list[dict[str, Any] | None | bool] = []
_QUOTA_LOCK = threading.Lock()


def iso(epoch: int) -> str:
    """Render one epoch second as the UTC timestamp operators compare with logs."""
    return datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def is_exhausted(text: str | None) -> bool:
    """Whether gh's stderr reports a spent installation quota, not a transient throttle."""
    return bool(EXHAUSTED.search(text or ""))


def reset_from_text(text: str | None, now: int | None = None) -> int | None:
    """An epoch or ``retry-after`` seconds named by the refusal itself."""
    found = NAMED_RESET.search(text or "")
    if found is None:
        return None
    value = int(found.group(1))
    if value >= 10**12:
        return value // 1000
    if value >= 10**9:
        return value
    return (int(time.time()) if now is None else now) + value


def _rate_limit(run: Callable[..., object] | None = None) -> dict[str, Any] | None:
    """The unchanged ``gh api rate_limit`` answer, read at most once per process.

    ``False`` records an unreadable answer, so later calls never probe again.
    """
    # Parallel reads reach this memo together; the lock keeps the probe at
    # most once per process instead of once per racing thread.
    with _QUOTA_LOCK:
        if _QUOTA:
            return _QUOTA[0] if isinstance(_QUOTA[0], dict) else None
        caller = run or (
            lambda command: subprocess.run(
                command, capture_output=True, text=True, check=False, timeout=PROBE_TIMEOUT
            )
        )
        resources: dict[str, Any] | None = None
        try:
            proc = caller(["gh", "api", "rate_limit"])
            if getattr(proc, "returncode", 1) == 0:
                body = json.loads(getattr(proc, "stdout", "") or "{}")
                found = body.get("resources") if isinstance(body, dict) else None
                resources = found if isinstance(found, dict) else None
        except (OSError, ValueError, TypeError, AttributeError, subprocess.SubprocessError):
            resources = None
        _QUOTA.append(resources if resources is not None else False)
        return resources


def probe_reset(run: Callable[..., object] | None = None) -> int | None:
    """Read the real reset time once per process; ``gh api rate_limit`` is free.

    The earliest spent bucket wins, so the answer covers a REST refusal and a
    GraphQL refusal with the same read. An unreadable answer stays unknown.
    """
    resources = _rate_limit(run) or {}
    spent = sorted(
        int(row["reset"])
        for row in resources.values()
        if isinstance(row, dict) and int(row.get("remaining") or 0) <= 0
        and int(row.get("reset") or 0) > 0
    )
    if spent:
        return spent[0]
    core = resources.get("core")
    return int((core or {}).get("reset") or 0) or None


def forget_probe() -> None:
    """Drop the per-process quota answer; tests use this instead of a new module load."""
    with _QUOTA_LOCK:
        _QUOTA.clear()


def bulk_read(args: list[str]) -> bool:
    """A read whose cost scales with the backlog rather than with one decision."""
    if not args:
        return False
    group, name = args[0], (args[1] if len(args) > 1 else "")
    if group in {"issue", "pr"} and name == "list":
        return True
    if group == "search":
        return True
    if group != "api":
        return False
    # A method or a body makes it a write, and a write is never refused.
    if any(
        flag in args
        for flag in ("-X", "--method", "-f", "-F", "--field", "--raw-field", "--input")
    ):
        return False
    joined = " ".join(args)
    return "--paginate" in args or any(
        suffix in joined for suffix in ("/comments", "/events", "/files")
    )


class GitHubBudgetRefused(factory_crash.GitHubCallError):
    """A pass stopped spending GitHub quota; the state names what it did not do."""

    outcome = "budget_refused"
    # A spent or low budget belongs to the whole pass, not to one item: the
    # per-item isolation in factory_crash must let it through so the pass can
    # report the explicit state instead of logging the same skip per item.
    pass_level = True

    def __init__(self, detail: str, reset_at: int | None = None,
                 skipped: list[str] | None = None) -> None:
        self.detail = detail
        self.reset_at = reset_at
        self.skipped = list(skipped or [])
        super().__init__(f"{detail} ({self.retry()})")

    def retry(self) -> str:
        return f"retry after {iso(self.reset_at)}" if self.reset_at else "reset time unknown"

    def describe(self) -> str:
        """The one explicit, non-fatal outcome line: state, skipped work, reset time."""
        return f"{self.detail}; {self.retry()}"

    def payload(self) -> dict[str, Any]:
        """The controller's honest degraded answer: no work assigned, reason and reset named."""
        return {
            "kind": "none",
            "reason": self.outcome,
            "detail": self.describe(),
            "skipped": list(self.skipped),
        }

    def announce(self, stream: object | None = None) -> None:
        """Make the state distinct from a crash: a warning annotation plus a readable line."""
        out = sys.stderr if stream is None else stream
        print(f"::warning title=GitHub budget::{self.describe()}", file=out)
        print(f"[factory-budget] {self.describe()} (epoch {self.reset_at or 0})", file=out)


class GitHubBudgetExhausted(GitHubBudgetRefused):
    """The installation's GitHub API budget is spent; nothing succeeds before it resets."""

    outcome = "budget_exhausted"

    def __init__(self, detail: str, reset_at: int | None = None,
                 skipped: list[str] | None = None) -> None:
        super().__init__(f"GitHub API budget exhausted: {detail}", reset_at, skipped)


class GitHubBudgetLow(GitHubBudgetRefused):
    """One bulk read was refused before it was spent, because the remaining budget is low."""

    outcome = "budget_low"

    def __init__(self, query: str, remaining: int, floor: int,
                 reset_at: int | None = None) -> None:
        super().__init__(
            f"budget low: skipped {query} (remaining {remaining} < floor {floor})",
            reset_at,
            [query],
        )
        self.query, self.remaining, self.floor = query, remaining, floor


class Guard:
    """One pass's view of the installation quota, shared by every factory gh path.

    The first look is a free ``gh api rate_limit`` read; every later gh call the
    pass makes is subtracted from it, so a long pass notices its own spending
    without another read. An unreadable quota never blocks: a local run without
    credentials keeps working, and a real refusal still lands as
    ``budget_exhausted``.
    """

    def __init__(
        self,
        floor: int | None = None,
        quota: Callable[[], Mapping[str, Any] | None] | None = None,
        enabled: bool = True,
    ) -> None:
        self.floor = floor if floor is not None else _floor()
        # Parallel reads record through the one shared guard (and its shallow
        # clones) from several threads, so the counter lives in a list box
        # shared with every clone beside the lock that guards it: no update
        # is lost and every clone reads the same total.
        self._lock = threading.Lock()
        self._spent: list[int] = [0]
        self.enabled = enabled
        self._quota = quota or (lambda: _rate_limit())

    @property
    def spent(self) -> int:
        with self._lock:
            return self._spent[0]

    @spent.setter
    def spent(self, value: int) -> None:
        with self._lock:
            self._spent[0] = value

    def remaining(self) -> int | None:
        spent = self.spent
        resources = self._quota()
        core = (resources or {}).get("core")
        value = (core or {}).get("remaining") if isinstance(core, Mapping) else None
        if not isinstance(value, int) or isinstance(value, bool):
            return None
        return max(0, value - spent)

    def check(self, args: list[str]) -> None:
        """Refuse one bulk read below the floor; a write or single read always passes."""
        if not self.enabled or not bulk_read(args):
            return
        remaining = self.remaining()
        if remaining is None or remaining >= self.floor:
            return
        raise GitHubBudgetLow(" ".join(args[:3]), remaining, self.floor, probe_reset())

    def record(self, args: list[str]) -> None:
        """Count one executed gh call against the pass's remaining budget."""
        del args
        # Overlapping snapshot reads record from two threads; the spend
        # total is a sum, so locking keeps it exact under any order.
        with self._lock:
            self._spent[0] += 1


def _floor() -> int:
    raw = os.environ.get(FLOOR_SETTING, "").strip()
    return int(raw) if raw.isdigit() and int(raw) > 0 else FLOOR


_GUARD: list[Guard] = []
_GUARD_LOCK = threading.Lock()


def guard() -> Guard:
    """The process-wide guard every factory transport shares."""
    with _GUARD_LOCK:
        if not _GUARD:
            _GUARD.append(Guard(enabled=os.environ.get(GUARD_SETTING, "1") != "0"))
        return _GUARD[0]


def forget_guard() -> None:
    """Drop the shared guard; tests use this between cases."""
    with _GUARD_LOCK:
        _GUARD.clear()


def detect(
    stderr: str | None, *, now: int | None = None, probe: Callable[..., object] | None = None
) -> GitHubBudgetExhausted | None:
    """Classify a gh failure: a budget refusal with a reset time, or ``None`` for anything else."""
    if not is_exhausted(stderr):
        return None
    reset = reset_from_text(stderr, now)
    if reset is None:
        reset = probe_reset(probe)
    return GitHubBudgetExhausted(factory_crash.short_message(stderr or ""), reset)


def inventory(
    issues: Callable[[], list[object]], prs: Callable[[], list[object]], *, parallel: bool = True
) -> dict[str, object]:
    """A run-local inventory, or an explicit empty one when the budget is spent.

    The caller writes this to the run's snapshot file, so a refused pass must
    still answer with the shape it promises; the reason rides alongside instead
    of a generic crash that leaves the file unwritten.

    The two inventories are independent reads (separate discovery files,
    separate gh subprocesses), so by default they overlap: the issues read
    no longer waits for -- nor delays -- the PR read. Observable behavior
    is the sequential loop's exactly: on success the same dict in the same
    key order; on failure the issues outcome wins (its budget payload, or
    its error raised as-is), then the PRs outcome, with ``announce()`` run
    once here in the calling thread. A caller whose two reads can reach
    shared state (a targeted PR read inside the issues read) passes
    ``parallel=False`` for the original sequential behavior.
    """
    if not parallel:
        try:
            return {"issues": issues(), "prs": prs()}
        except GitHubBudgetRefused as error:
            error.announce()
            return {**error.payload(), "issues": [], "prs": []}
    outcomes: list[tuple[list[object] | None, BaseException | None]] = []
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(issues), pool.submit(prs)]
        for future in futures:
            try:
                outcomes.append((future.result(), None))
            except BaseException as error:  # collected, decided below in input order
                outcomes.append((None, error))
    for _values, outcome_error in outcomes:
        if outcome_error is None:
            continue
        if isinstance(outcome_error, GitHubBudgetRefused):
            outcome_error.announce()
            return {**outcome_error.payload(), "issues": [], "prs": []}
        raise outcome_error
    issues_values, prs_values = outcomes[0][0], outcomes[1][0]
    assert issues_values is not None and prs_values is not None
    return {"issues": issues_values, "prs": prs_values}


def degraded_cli(
    main: Callable[[], object],
    *,
    json_out: bool = False,
    render: Callable[[GitHubBudgetRefused], object] | None = None,
) -> int:
    """Run a pass entry point; a refused budget becomes one explicit, non-fatal outcome.

    The pass keeps whatever work it already printed or persisted; this only
    replaces the generic crash with the honest state the console already reads
    (a failed control run is no longer implied where the work simply stopped).
    """
    try:
        return int(main() or 0)  # type: ignore[call-overload]
    except GitHubBudgetRefused as error:
        error.announce()
        if json_out:
            payload = render(error) if render is not None else error.payload()
            print(json.dumps(payload, sort_keys=True))
        return 0


def main(argv: list[str] | None = None) -> int:
    """Explain the current budget state for one adopter, without spending a request."""
    import argparse

    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("stderr", nargs="?", default="", help="a gh error to classify")
    args = parser.parse_args(argv)
    error = detect(args.stderr)
    if error is None:
        print(json.dumps({"outcome": "within-budget", "guard_floor": guard().floor}))
        return 0
    error.announce(sys.stdout)
    print(json.dumps(error.payload(), sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(factory_crash.run(main))
