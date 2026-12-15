"""Run doctor's live checks concurrently, each under its own GitHub budget.

The live checks used to share one deadline: whichever ran first could eat
it, and the rest were reported as one "checks skipped" row without ever
reading GitHub. Now each check runs on its own GitHub clone under its own
budget, so a slow read degrades only its own row to "timed out" while its
siblings still report. Rows keep the sequential order callers render.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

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
