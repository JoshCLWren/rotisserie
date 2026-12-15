"""Run doctor's live checks concurrently, each under its own GitHub budget.

The live checks used to share one deadline: whichever ran first could eat
it, and the rest were reported as one "checks skipped" row without ever
reading GitHub. Now each check runs on its own GitHub clone under its own
budget, so a slow read degrades only its own row to "timed out" while its
siblings still report. Rows keep the sequential order callers render.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import cast

from rotisserie.factory_console.github import (
    GitHub,
    GitHubError,
    GitHubRateLimitError,
    GitHubTimeoutError,
)
from rotisserie.factory_console.service.doctor_published import Finding

# Seconds past a check's GitHub budget to let it finish local work (or notice
# its deadline on its next GitHub call) before reporting it as timed out.
JOIN_GRACE = 1.0

type LiveCheck = tuple[str, Callable[[GitHub], Finding]]

# Concurrent per-item reads inside one check stay under this ceiling:
# gh subprocess spawns are the scarce resource (the same bound the
# failures task graph uses).
DEFAULT_WORKERS = 6


def timed_out_finding(name: str) -> Finding:
    return Finding(
        name,
        "warn",
        "timed out; not checked (GitHub did not answer in time)",
        "baste doctor again later; if it keeps timing out, check GitHub status and your connection",
    )


def _run_one(
    name: str, check: Callable[[GitHub], Finding], github: GitHub, budget: float
) -> Finding | GitHubRateLimitError:
    try:
        with github.bounded(budget):
            return check(github)
    except GitHubTimeoutError:
        return timed_out_finding(name)
    except GitHubRateLimitError as exc:
        return exc
    except GitHubError as exc:
        return Finding(name, "warn", f"could not check: {exc}")


def parallel_reads[ItemT, ResultT](
    github: GitHub,
    items: Sequence[ItemT],
    fetch: Callable[[GitHub, ItemT], ResultT],
    *,
    workers: int = DEFAULT_WORKERS,
) -> list[ResultT]:
    """Run ``fetch(clone, item)`` per item on a bounded pool, in item order.

    Each item runs on its own GitHub clone under whatever remains of
    ``github``'s deadline, so a slow item degrades inside the caller's
    budget exactly as the sequential loop would, and clone call counts
    are summed back onto ``github`` when the pool drains. Error
    semantics match sequential first-failure exactly: every item's
    exception is collected with its index, the pool fully drains, and
    then the earliest-index exception is re-raised whatever its type —
    an earlier GitHubError beats a later ValueError and vice versa.
    The one inherent difference is fetch extent: parallel submission
    has already fetched later items when the first failure surfaces,
    where sequential stopped fetching there.
    """
    if not items:
        return []
    remaining_fn = getattr(github, "_remaining", None)
    remaining = remaining_fn() if callable(remaining_fn) else None
    deadline = None if remaining is None else time.monotonic() + remaining

    def run(item: ItemT) -> tuple[ResultT | None, Exception | None, int]:
        # Cloneless clients (test doubles) are shared as-is; their calls
        # already land on the base counter, so only real clones sum back.
        factory = getattr(github, "clone", None)
        clone = factory() if callable(factory) else github
        counted = (
            clone
            if clone is not github and isinstance(getattr(clone, "calls", None), int)
            else None
        )
        try:
            if deadline is None:
                value = fetch(clone, item)
            else:
                with clone.bounded(max(0.0, deadline - time.monotonic())):
                    value = fetch(clone, item)
        except Exception as exc:
            return None, exc, counted.calls if counted is not None else 0
        return value, None, counted.calls if counted is not None else 0

    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="baste-doctor-reads") as pool:
        futures = [pool.submit(run, item) for item in items]
        values: list[ResultT | None] = []
        errors: dict[int, Exception] = {}
        total_calls = 0
        for index, future in enumerate(futures):
            value, exc, calls = future.result()
            total_calls += calls
            values.append(value)
            if exc is not None:
                errors[index] = exc
    if isinstance(getattr(github, "calls", None), int):
        github.calls += total_calls
    if errors:
        raise errors[min(errors)]
    return cast(list[ResultT], values)


def run_live_checks(github: GitHub, checks: list[LiveCheck], budget: float) -> list[Finding]:
    """Run every check at once, each bounded by ``budget`` seconds of GitHub calls.

    A check that runs past its budget degrades to its own "timed out" row;
    siblings are unaffected. A rate limit anywhere yields one "GitHub API"
    failure row, after the first rate-limited check in list order, as the
    sequential scan did. Row order is the callers' list order, not
    completion order.
    """
    if not checks:
        return []
    pool = ThreadPoolExecutor(max_workers=len(checks), thread_name_prefix="baste-doctor")
    futures = [pool.submit(_run_one, name, check, github.clone(), budget) for name, check in checks]
    deadline = time.monotonic() + budget + JOIN_GRACE
    found: list[Finding] = []
    blocker: GitHubRateLimitError | None = None
    try:
        for (name, _check), future in zip(checks, futures, strict=True):
            try:
                result = future.result(timeout=max(0.0, deadline - time.monotonic()))
            except TimeoutError:
                result = timed_out_finding(name)
            if isinstance(result, GitHubRateLimitError):
                found.append(Finding(name, "warn", "not checked: GitHub API is rate limited"))
                if blocker is None:
                    blocker = result
                    found.append(
                        Finding(
                            "GitHub API",
                            "fail",
                            str(result),
                            secondary_limit=result.secondary,
                            retry_after_seconds=result.retry_after_seconds,
                        )
                    )
            else:
                found.append(result)
    finally:
        pool.shutdown(wait=False)
    return found
